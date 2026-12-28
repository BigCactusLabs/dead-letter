"""Synthetic regressions for directory intent, retained inline images and parse failures."""

from __future__ import annotations

import base64
import sys
from email import policy
from email.message import EmailMessage
from pathlib import Path

import pytest
import yaml

from dead_letter.core import ConvertOptions, convert, convert_dir
from dead_letter.core._pipeline import (
    _resolve_output_target,
    convert_to_bundle_with_diagnostics,
)


def _write_message(path: Path, subject: str) -> bytes:
    message = EmailMessage(policy=policy.SMTP)
    message["From"] = "sender@example.com"
    message["To"] = "reader@example.com"
    message["Subject"] = subject
    message.set_content("Synthetic conversion test.")
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = message.as_bytes()
    path.write_bytes(raw)
    return raw


@pytest.mark.parametrize("name", ["out.md", "OUT.MD"])
def test_existing_md_directory_is_not_an_explicit_file(tmp_path: Path, name: str) -> None:
    output = tmp_path / name
    output.mkdir()
    assert _resolve_output_target(tmp_path / "input.eml", "Readable subject", output) == (
        output / "readable-subject.md"
    )


def test_trailing_separator_preserves_directory_intent(tmp_path: Path) -> None:
    output = tmp_path / "new.md"
    assert _resolve_output_target(tmp_path / "input.eml", "Readable subject", f"{output}/") == (
        output / "readable-subject.md"
    )
    assert not output.exists()


@pytest.mark.parametrize("output_name", ["out", "out.md", "OUT.MD"])
@pytest.mark.parametrize("preexisting", [False, True])
def test_directory_conversion_preserves_md_suffixed_subdirectories(
    tmp_path: Path, output_name: str, preexisting: bool,
) -> None:
    inbox = tmp_path / "inbox"
    sources = {
        inbox / "root.eml": _write_message(inbox / "root.eml", "Root message"),
        inbox / "project.md" / "nested.eml": _write_message(
            inbox / "project.md" / "nested.eml", "Nested message",
        ),
    }
    output = tmp_path / output_name
    if preexisting:
        output.mkdir()

    results = convert_dir(inbox, output=output)

    assert len(results) == 2
    assert all(result.success for result in results), [result.error for result in results]
    assert {result.output for result in results} == {
        output / "root-message.md", output / "project.md" / "nested-message.md",
    }
    assert (output / "root-message.md").is_file()
    assert (output / "project.md" / "nested-message.md").is_file()
    assert {path: path.read_bytes() for path in sources} == sources


def test_explicit_markdown_file_and_collision_behavior_are_unchanged(tmp_path: Path) -> None:
    source = tmp_path / "input.eml"
    raw = _write_message(source, "Do not use this name")
    target = tmp_path / "chosen.md"
    first = convert(source, output=target)
    second = convert(source, output=target)
    assert first.success and second.success
    assert first.output == target
    assert second.output == tmp_path / "chosen-2.md"
    assert source.read_bytes() == raw


def test_single_conversion_accepts_an_explicit_md_directory_string(tmp_path: Path) -> None:
    source = tmp_path / "input.eml"
    _write_message(source, "Readable subject")
    output = tmp_path / "new.md"
    result = convert(source, output=f"{output}/")
    assert result.success, result.error
    assert result.output == output / "readable-subject.md"
    assert result.output.is_file()


def test_directory_dry_run_does_not_create_output_or_delete_sources(tmp_path: Path) -> None:
    source = tmp_path / "inbox" / "project.md" / "input.eml"
    raw = _write_message(source, "Dry run")
    output = tmp_path / "out.md"
    results = convert_dir(
        source.parent.parent, output=output,
        options=ConvertOptions(dry_run=True, delete_eml=True),
    )
    assert len(results) == 1 and results[0].success
    assert results[0].output is None
    assert not output.exists()
    assert source.read_bytes() == raw


_CHART_PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256))


def _write_inline_message(path: Path, *, shared_signature: bool = False, only_signature: bool = False) -> bytes:
    message = EmailMessage(policy=policy.SMTP)
    message["From"] = "sender@example.com"
    message["To"] = "reader@example.com"
    message["Subject"] = "Retain the chart"
    html = '<p>Current message.</p>'
    if not only_signature:
        html += '<p><img src="cid:chart" alt="Chart" width="640" height="480"></p>'
    if shared_signature or only_signature:
        html += '<div class="gmail_signature"><img src="cid:chart" alt="Signature"></div>'
    message.set_content(html, subtype="html")
    message.add_related(
        _CHART_PNG, maintype="image", subtype="png", cid="<chart>",
        filename="chart.png", disposition="inline", cte="base64",
    )
    raw = message.as_bytes()
    path.write_bytes(raw)
    return raw


@pytest.mark.parametrize("strip_signature, strip_tracking, embed", [
    (False, False, True),
    (False, True, False),
    (False, True, True),
    (True, False, True),
    (True, True, True),
])
def test_bundle_keeps_visible_inline_image_when_embedding_and_filtering(
    tmp_path: Path, strip_signature: bool, strip_tracking: bool, embed: bool,
) -> None:
    source = tmp_path / "input.eml"
    raw = _write_inline_message(source)
    result, diagnostics = convert_to_bundle_with_diagnostics(
        source, bundle_root=tmp_path / "cabinet", source_handling="copy",
        options=ConvertOptions(
            embed_inline_images=embed, strip_signature_images=strip_signature,
            strip_tracking_pixels=strip_tracking,
        ),
    )
    assert result.success, result.error
    assert [(path.name, path.read_bytes()) for path in result.attachments] == [
        ("chart.png", _CHART_PNG),
    ]
    assert result.markdown is not None
    markdown = result.markdown.read_text(encoding="utf-8")
    front_matter = yaml.safe_load(markdown.split("---", 2)[1])
    assert front_matter["attachments"] == ["chart.png"]
    assert front_matter["attachment_files"] == ["attachments/chart.png"]
    assert diagnostics is not None
    assert diagnostics["attachments"] == {"referenced": 1, "retained": 1}
    assert source.read_bytes() == raw


@pytest.mark.parametrize("embed", [False, True])
def test_signature_image_sharing_a_cid_does_not_remove_body_image(tmp_path: Path, embed: bool) -> None:
    source = tmp_path / "input.eml"
    raw = _write_inline_message(source, shared_signature=True)
    result, diagnostics = convert_to_bundle_with_diagnostics(
        source, bundle_root=tmp_path / "cabinet", source_handling="copy",
        options=ConvertOptions(strip_signature_images=True, embed_inline_images=embed),
    )
    assert result.success, result.error
    assert len(result.attachments) == 1
    assert result.attachments[0].read_bytes() == _CHART_PNG
    assert result.markdown is not None
    markdown = result.markdown.read_text(encoding="utf-8")
    destination = (
        "data:image/png;base64," + base64.b64encode(_CHART_PNG).decode("ascii")
        if embed else "cid:chart"
    )
    assert f"({destination})" in markdown
    assert "![Signature]" not in markdown
    assert diagnostics is not None
    assert len(diagnostics["stripped_images"]) == 1
    assert diagnostics["attachments"] == {"referenced": 1, "retained": 1}
    assert source.read_bytes() == raw


def test_signature_only_image_is_still_removed(tmp_path: Path) -> None:
    source = tmp_path / "input.eml"
    raw = _write_inline_message(source, only_signature=True)
    result, diagnostics = convert_to_bundle_with_diagnostics(
        source, bundle_root=tmp_path / "cabinet", source_handling="copy",
        options=ConvertOptions(strip_signature_images=True, embed_inline_images=True),
    )
    assert result.success, result.error
    assert result.attachments == []
    assert result.markdown is not None
    assert "data:image/png;base64," not in result.markdown.read_text(encoding="utf-8")
    assert diagnostics is not None
    assert diagnostics["attachments"] == {"referenced": 1, "retained": 0}
    assert source.read_bytes() == raw


_PHOTO = b"\xff\xd8\xff\xe0" + bytes(64)
_PHOTO_DATA_URI = "data:image/jpeg;base64," + base64.b64encode(_PHOTO).decode("ascii")


def _write_photo_message(path: Path, *, html: str | None = None) -> bytes:
    """A phone-style inline photo with Content-ID <IMG_1234@phone> after a text or HTML body."""
    photo = (
        "Content-Type: image/jpeg\r\nContent-ID: <IMG_1234@phone>\r\n"
        'Content-Disposition: inline; filename="IMG_1234.jpg"\r\n'
        "Content-Transfer-Encoding: base64\r\n\r\n"
        + base64.b64encode(_PHOTO).decode("ascii") + "\r\n"
    )
    if html is None:
        container, first = "mixed", "Content-Type: text/plain\r\n\r\nPhoto of the damage attached.\r\n"
    else:
        container, first = "related", f"Content-Type: text/html\r\n\r\n{html}\r\n"
    raw = (
        "From: alice@example.com\r\nTo: bob@example.com\r\nSubject: Damage\r\nMIME-Version: 1.0\r\n"
        f'Content-Type: multipart/{container}; boundary="B"\r\n\r\n'
        f"--B\r\n{first}--B\r\n{photo}--B--\r\n"
    ).encode("ascii")
    path.write_bytes(raw)
    return raw


def _front_matter_attachments(markdown_path: Path | None) -> list[str]:
    assert markdown_path is not None
    return yaml.safe_load(markdown_path.read_text(encoding="utf-8").split("---", 2)[1])["attachments"]


@pytest.mark.parametrize("strip", [
    {"strip_signature_images": True},
    {"strip_tracking_pixels": True},
    {"strip_signature_images": True, "strip_tracking_pixels": True},
])
def test_strip_options_keep_an_inline_photo_the_body_does_not_reference(
    tmp_path: Path, strip: dict[str, bool],
) -> None:
    # A phone sends a photo inline beside a plain-text body (#400). The strip
    # options remove only images the filter strips, so the photo stays, as it
    # does with default options, and convert and the bundle list the same files.
    source = tmp_path / "photo.eml"
    raw = _write_photo_message(source)
    options = ConvertOptions(**strip)

    converted = convert(source, output=tmp_path / "photo.md", options=options)
    result, diagnostics = convert_to_bundle_with_diagnostics(
        source, bundle_root=tmp_path / "cabinet", source_handling="copy", options=options,
    )

    assert converted.success, converted.error
    assert result.success, result.error
    assert _front_matter_attachments(converted.output) == ["IMG_1234.jpg"]
    assert [(path.name, path.read_bytes()) for path in result.attachments] == [("IMG_1234.jpg", _PHOTO)]
    assert _front_matter_attachments(result.markdown) == ["IMG_1234.jpg"]
    assert diagnostics is not None
    assert diagnostics["attachments"] == {"referenced": 1, "retained": 1}
    assert source.read_bytes() == raw


@pytest.mark.parametrize("src", ["CID:IMG_1234@phone", "cid:IMG_1234%40phone", "Cid:IMG_1234%40phone"])
@pytest.mark.parametrize("strip", [False, True])
@pytest.mark.parametrize("embed", [False, True])
def test_any_cid_spelling_keeps_and_embeds_its_image(
    tmp_path: Path, src: str, strip: bool, embed: bool,
) -> None:
    # The cid scheme is case-insensitive (RFC 3986), and %40 is "@" (RFC 2392).
    source = tmp_path / "related.eml"
    _write_photo_message(source, html=f'<p>See <img src="{src}" alt="Damage" width="400" height="300"></p>')
    options = ConvertOptions(
        embed_inline_images=embed, strip_signature_images=strip, strip_tracking_pixels=strip,
    )

    result, diagnostics = convert_to_bundle_with_diagnostics(
        source, bundle_root=tmp_path / "cabinet", source_handling="copy", options=options,
    )

    assert result.success, result.error
    assert [(path.name, path.read_bytes()) for path in result.attachments] == [("IMG_1234.jpg", _PHOTO)]
    assert result.markdown is not None
    destination = _PHOTO_DATA_URI if embed else src
    assert f"![Damage]({destination})" in result.markdown.read_text(encoding="utf-8")
    assert diagnostics is not None
    assert diagnostics["attachments"] == {"referenced": 1, "retained": 1}


@pytest.mark.parametrize("src", ["cid:IMG_1234@phone", "CID:IMG_1234@phone", "cid:IMG_1234%40phone"])
def test_stripped_signature_image_is_omitted_for_any_cid_spelling(tmp_path: Path, src: str) -> None:
    source = tmp_path / "signature.eml"
    _write_photo_message(
        source, html=f'<p>Regards</p><div class="gmail_signature"><img src="{src}" alt="Logo"></div>',
    )
    options = ConvertOptions(strip_signature_images=True)

    converted = convert(source, output=tmp_path / "signature.md", options=options)
    result, diagnostics = convert_to_bundle_with_diagnostics(
        source, bundle_root=tmp_path / "cabinet", source_handling="copy", options=options,
    )

    assert converted.success, converted.error
    assert result.success, result.error
    assert _front_matter_attachments(converted.output) == []
    assert result.attachments == []
    assert _front_matter_attachments(result.markdown) == []
    assert result.markdown is not None
    assert "![Logo]" not in result.markdown.read_text(encoding="utf-8")
    assert diagnostics is not None
    assert diagnostics["attachments"] == {"referenced": 1, "retained": 0}


@pytest.mark.parametrize(("body_src", "signature_src"), [
    ("cid:IMG_1234@phone", "CID:IMG_1234%40phone"),
    ("CID:IMG_1234%40phone", "cid:IMG_1234@phone"),
])
def test_body_image_keeps_its_file_when_a_stripped_copy_spells_the_cid_differently(
    tmp_path: Path, body_src: str, signature_src: str,
) -> None:
    source = tmp_path / "shared.eml"
    _write_photo_message(source, html=(
        f'<p><img src="{body_src}" alt="Damage" width="400" height="300"></p>'
        f'<div class="gmail_signature"><img src="{signature_src}" alt="Logo"></div>'
    ))

    result, diagnostics = convert_to_bundle_with_diagnostics(
        source, bundle_root=tmp_path / "cabinet", source_handling="copy",
        options=ConvertOptions(strip_signature_images=True),
    )

    assert result.success, result.error
    assert [(path.name, path.read_bytes()) for path in result.attachments] == [("IMG_1234.jpg", _PHOTO)]
    assert result.markdown is not None
    markdown = result.markdown.read_text(encoding="utf-8")
    assert f"![Damage]({body_src})" in markdown
    assert "![Logo]" not in markdown
    assert diagnostics is not None
    assert len(diagnostics["stripped_images"]) == 1
    assert diagnostics["attachments"] == {"referenced": 1, "retained": 1}


def _write_deeply_nested_multipart(path: Path) -> bytes:
    # Deeper than the interpreter recursion limit, so the MIME parser cannot
    # build the tree. mail-parser reports this as MailParserRecursionError.
    depth = sys.getrecursionlimit() * 2
    lines = ["From: sender@example.com", "To: reader@example.com",
             "Subject: Deep nesting", "MIME-Version: 1.0"]
    for level in range(depth):
        lines += [f'Content-Type: multipart/mixed; boundary="b{level}"', "", f"--b{level}"]
    lines += ["Content-Type: text/plain", "", "Synthetic deeply nested body."]
    lines += [f"--b{level}--" for level in reversed(range(depth))]
    raw = "\r\n".join(lines).encode("ascii")
    path.write_bytes(raw)
    return raw


def test_too_deeply_nested_message_is_a_conversion_failure(tmp_path: Path) -> None:
    source = tmp_path / "deep.eml"
    raw = _write_deeply_nested_multipart(source)

    result = convert(source, output=tmp_path / "out")

    assert result.success is False
    assert result.error and "too deep" in result.error
    assert result.output is None
    assert not (tmp_path / "out").exists()
    assert source.read_bytes() == raw


def test_too_deeply_nested_message_is_a_bundle_failure(tmp_path: Path) -> None:
    source = tmp_path / "deep.eml"
    raw = _write_deeply_nested_multipart(source)

    result, _diagnostics = convert_to_bundle_with_diagnostics(
        source, bundle_root=tmp_path / "bundles", source_handling="copy",
    )

    assert result.success is False
    assert result.error and "too deep" in result.error
    assert result.bundle is None
    assert source.read_bytes() == raw
