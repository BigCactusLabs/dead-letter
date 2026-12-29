"""Inline images when the source ``.eml`` is deleted: nothing is lost silently.

A bundle keeps the file of a stripped inline image. A flat note, which has no
attachment files, keeps the inline images it embeds.
"""

from __future__ import annotations

import base64
import io
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest
import yaml

from dead_letter.core import (
    BundleResult,
    ConvertOptions,
    convert,
    convert_bytes,
    convert_dir,
    convert_stream,
    convert_to_bundle,
    iter_convert_dir,
)
from dead_letter.core._pipeline import convert_to_bundle_with_diagnostics, render_eml_to_markdown
from dead_letter.core.hidden_text import HiddenTextStats
from dead_letter.core.image_filter import filter_images_with_remaining_cids
from dead_letter.core.attachments import MAX_EMBEDDED_INLINE_IMAGE_REPEATS

PNG = b"\x89PNG\r\n\x1a\n" + bytes(24)
LAYER_1 = b"\x89PNG\r\n\x1a\n" + b"1" * 24
LAYER_3 = b"\x89PNG\r\n\x1a\n" + b"3" * 24
LAYER_4 = b"\x89PNG\r\n\x1a\n" + b"4" * 24
REMOTE_LOGO = "https://cdn.example/logo.png"
PIXEL = "https://track.example/open.gif"

LOGO_HTML = '<p>Hello.</p><div class="gmail_signature">Ann<br><img src="cid:sig@x"></div>'
LAYERS_HTML = (
    '<p>Hello.</p><p><img src="cid:logo@x"></p>'
    f'<div class="gmail_signature">Ann<img src="cid:wrapped@x"><img src="{REMOTE_LOGO}?1"></div>'
    f'<img src="cid:sibling@x"><img src="{REMOTE_LOGO}?4">'
    f'<p>Tail <img src="{REMOTE_LOGO}"><img src="{PIXEL}" width="1" height="1"></p>'
    '<p style="display:none">CONCEALED <img src="cid:logo@x"></p>'
)
LAYERS = {"logo@x": LAYER_3, "wrapped@x": LAYER_1, "sibling@x": LAYER_4}


def _uri(payload: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(payload).decode()


def _message(html: str, images: dict[str, bytes], *, subtype: str = "png") -> EmailMessage:
    message = EmailMessage()
    message["From"] = "sender@example.com"
    message["Subject"] = "note"
    message.set_content(html, subtype="html")
    for cid, payload in images.items():
        message.add_related(
            payload, "image", subtype, cid=f"<{cid}>", filename=f"{cid.split('@')[0]}.png", disposition="inline",
        )
    return message


def _source(tmp_path: Path, message: EmailMessage | bytes, name: str = "mail.eml") -> Path:
    source = tmp_path / name
    source.write_bytes(message if isinstance(message, bytes) else bytes(message))
    return source


def _front(markdown: str) -> dict[str, Any]:
    return yaml.safe_load(markdown.split("---\n", 2)[1])


def _bundle(
    tmp_path: Path, message: EmailMessage | bytes, handling: Any, **options: Any,
) -> tuple[Path, BundleResult, str | None, dict[str, Any]]:
    source = _source(tmp_path, message)
    result, diagnostics = convert_to_bundle_with_diagnostics(
        source, bundle_root=tmp_path / "cabinet", options=ConvertOptions(**options), source_handling=handling,
    )
    assert result.success, result.error
    assert diagnostics is not None
    markdown = None if result.dry_run or result.markdown is None else result.markdown.read_text(encoding="utf-8")
    return source, result, markdown, diagnostics


def _codes(diagnostics: dict[str, Any]) -> list[str]:
    return [warning["code"] for warning in diagnostics["warnings"]]


# --- bundles ------------------------------------------------------------------


@pytest.mark.parametrize("handling", ["copy", "move"])
def test_bundle_omits_a_stripped_image_while_the_source_is_kept(tmp_path: Path, handling: str) -> None:
    source, result, markdown, diagnostics = _bundle(tmp_path, _message(LOGO_HTML, {"sig@x": PNG}), handling)

    assert markdown is not None and "<img" not in markdown and "cid:" not in markdown
    assert result.attachments == []
    assert _front(markdown)["attachments"] == [] and "attachment_files" not in _front(markdown)
    assert [image["reference"] for image in diagnostics["stripped_images"]] == ["cid:sig@x"]
    assert diagnostics["attachments"] == {"referenced": 1, "retained": 0}
    assert "attachment_discarded_with_source_deleted" not in _codes(diagnostics)
    # The omitted bytes are still in the source, wherever it now is.
    assert source.exists() is (handling == "copy")
    assert result.source_artifact is not None
    assert base64.b64encode(PNG) in result.source_artifact.read_bytes().replace(b"\n", b"")


@pytest.mark.parametrize("embed", [False, True])
def test_bundle_keeps_the_file_of_a_stripped_image_when_the_source_is_deleted(tmp_path: Path, embed: bool) -> None:
    source, result, markdown, diagnostics = _bundle(
        tmp_path, _message(LOGO_HTML, {"sig@x": PNG}), "delete", embed_inline_images=embed,
    )

    assert not source.exists() and result.source_artifact is None
    assert [path.read_bytes() for path in result.attachments] == [PNG]
    assert markdown is not None
    front = _front(markdown)
    assert front["attachments"] == ["sig.png"]
    assert front["attachment_files"] == ["attachments/sig.png"]
    # Retained as a file, still stripped from the note.
    body = markdown.split("---\n", 2)[2]
    assert "![" not in body and "cid:" not in body and "data:" not in body
    assert [image["reference"] for image in diagnostics["stripped_images"]] == ["cid:sig@x"]
    assert diagnostics["attachments"] == {"referenced": 1, "retained": 1}
    assert diagnostics["warnings"] == []
    assert diagnostics["state"] == "normal"


def test_bundle_delete_embeds_the_body_image_only(tmp_path: Path) -> None:
    html = f'<p>See <img src="cid:photo@x"> and <a href="cid:sig@x">that</a></p>{LOGO_HTML}'
    _source_path, result, markdown, _diagnostics = _bundle(
        tmp_path, _message(html, {"photo@x": LAYER_3, "sig@x": PNG}), "delete", embed_inline_images=True,
    )

    assert sorted(path.read_bytes() for path in result.attachments) == sorted([PNG, LAYER_3])
    assert markdown is not None
    assert _uri(LAYER_3) in markdown
    # Not even through a link that names the same part.
    assert _uri(PNG) not in markdown


def test_bundle_delete_keeps_stripped_images_that_share_a_file_name(tmp_path: Path) -> None:
    html = LOGO_HTML.replace("</div>", '<img src="cid:sig@y"></div>')
    _source_path, result, _markdown, diagnostics = _bundle(
        tmp_path, _message(html, {"sig@x": PNG, "sig@y": LAYER_1}), "delete",
    )
    assert sorted(path.read_bytes() for path in result.attachments) == sorted([PNG, LAYER_1])
    assert diagnostics["attachments"] == {"referenced": 2, "retained": 2}


def test_bundle_delete_dry_run_reports_the_same_retention(tmp_path: Path) -> None:
    message = _message(LOGO_HTML, {"sig@x": PNG})
    source, result, _markdown, preview = _bundle(tmp_path, message, "delete", dry_run=True)

    assert source.read_bytes() == bytes(message)
    assert not (tmp_path / "cabinet").exists()
    assert result.attachments == []  # A dry run writes no file to list.
    assert _codes(preview) == []
    _source_path, _result, _markdown, real = _bundle(tmp_path, message, "delete")
    assert preview == real
    assert preview["attachments"] == {"referenced": 1, "retained": 1}


def test_bundle_delete_still_warns_when_a_payload_is_unrecoverable(tmp_path: Path) -> None:
    raw = (
        b"From: a@example.com\nSubject: broken\nMIME-Version: 1.0\n"
        b"Content-Type: multipart/mixed; boundary=B\n\n"
        b"--B\nContent-Type: text/plain\n\nHello\n"
        b"--B\nContent-Type: application/pdf\nContent-Disposition: attachment; filename=bad.pdf\n"
        b"Content-Transfer-Encoding: base64\n\nA\n--B--\n"
    )
    source, result, markdown, diagnostics = _bundle(tmp_path, raw, "delete")

    assert not source.exists()
    assert result.attachments == []
    assert markdown is not None and _front(markdown)["attachments"] == []
    assert diagnostics["attachments"] == {"referenced": 1, "retained": 0}
    assert {"mime_defect", "attachment_discarded_with_source_deleted"} <= set(_codes(diagnostics))
    assert diagnostics["state"] in {"degraded", "review_recommended"}


@pytest.mark.parametrize("handling", ["copy", "move"])
def test_bundle_ignores_the_delete_eml_option(tmp_path: Path, handling: str) -> None:
    message = _message(LAYERS_HTML, LAYERS)
    source = _source(tmp_path, message)
    outputs = []
    for name, delete_eml in (("plain", False), ("flagged", True)):
        source.write_bytes(bytes(message))
        result, diagnostics = convert_to_bundle_with_diagnostics(
            source, bundle_root=tmp_path / name, source_handling=handling,  # type: ignore[arg-type]
            options=ConvertOptions(delete_eml=delete_eml, embed_inline_images=True),
        )
        assert result.success and result.markdown is not None
        assert result.source_artifact is not None and result.source_artifact.read_bytes() == bytes(message)
        assert source.exists() is (handling == "copy")
        assert result.attachments == []
        outputs.append((result.markdown.read_bytes(), diagnostics))
    assert outputs[0] == outputs[1]
    assert b"data:" not in outputs[1][0]


# --- flat notes ---------------------------------------------------------------


def _flat(tmp_path: Path, message: EmailMessage | bytes, **options: Any) -> tuple[Any, str, Path]:
    source = _source(tmp_path, message)
    result = convert(source, output=tmp_path / "out.md", options=ConvertOptions(**options))
    assert result.success, result.error
    assert result.output is not None
    markdown = result.output.read_text(encoding="utf-8")
    result.output.unlink()
    return result, markdown, source


def test_flat_delete_embeds_inline_images_of_every_signature_layer(tmp_path: Path) -> None:
    result, markdown, source = _flat(
        tmp_path, _message(LAYERS_HTML, LAYERS), delete_eml=True, embed_inline_images=True,
    )

    assert not source.exists()
    for payload in LAYERS.values():
        assert markdown.count(_uri(payload)) == 1
    assert "cid:" not in markdown
    assert result.attachments == _front(markdown)["attachments"] == ["logo.png", "wrapped.png", "sibling.png"]
    # Only inline images are exempt.
    assert "cdn.example" not in markdown and "track.example" not in markdown
    assert "CONCEALED" not in markdown


def test_flat_embedding_strips_signature_images_while_the_source_is_kept(tmp_path: Path) -> None:
    result, markdown, source = _flat(tmp_path, _message(LAYERS_HTML, LAYERS), embed_inline_images=True)

    assert source.exists()
    assert "data:" not in markdown and "cid:" not in markdown
    assert result.attachments == _front(markdown)["attachments"] == []


@pytest.mark.parametrize("dry_run", [False, True])
def test_flat_delete_without_embedding_strips_as_usual(tmp_path: Path, dry_run: bool) -> None:
    source = _source(tmp_path, _message(LAYERS_HTML, LAYERS))
    result = convert(source, output=tmp_path / "out.md", options=ConvertOptions(delete_eml=True, dry_run=dry_run))

    assert result.success
    assert source.exists() is dry_run
    assert result.attachments == []
    if not dry_run:
        assert "cid:" not in (tmp_path / "out.md").read_text(encoding="utf-8")


def test_flat_dry_run_lists_what_a_deleting_run_keeps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from dead_letter.core import _pipeline

    rendered: list[str] = []
    real = _pipeline._run_pipeline

    def spy(*args: Any, **kwargs: Any) -> Any:
        result, markdown = real(*args, **kwargs)
        rendered.append(markdown)
        return result, markdown

    monkeypatch.setattr(_pipeline, "_run_pipeline", spy)
    message = _message(LAYERS_HTML, LAYERS)
    source = _source(tmp_path, message)
    preview = convert(
        source, output=tmp_path / "out.md",
        options=ConvertOptions(delete_eml=True, embed_inline_images=True, dry_run=True),
    )

    assert preview.success and preview.dry_run and preview.output is None
    assert source.read_bytes() == bytes(message)
    assert not (tmp_path / "out.md").exists()
    real_run, markdown, _source_path = _flat(tmp_path, message, delete_eml=True, embed_inline_images=True)
    assert preview.attachments == real_run.attachments == ["logo.png", "wrapped.png", "sibling.png"]
    assert rendered == [markdown, markdown]


@pytest.mark.parametrize("function", [convert_dir, iter_convert_dir])
@pytest.mark.parametrize("dry_run", [False, True])
def test_directory_conversion_follows_the_flat_rule(tmp_path: Path, function: Any, dry_run: bool) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    source = _source(inbox, _message(LAYERS_HTML, LAYERS))
    (result,) = function(
        inbox, output=tmp_path / "out",
        options=ConvertOptions(delete_eml=True, embed_inline_images=True, dry_run=dry_run),
    )

    assert result.success, result.error
    assert source.exists() is dry_run
    assert result.attachments == ["logo.png", "wrapped.png", "sibling.png"]
    if not dry_run:
        markdown = result.output.read_text(encoding="utf-8")
        assert all(_uri(payload) in markdown for payload in LAYERS.values())


def test_flat_delete_with_only_signature_images_stripped_shares_the_hidden_text_pass(tmp_path: Path) -> None:
    _result, markdown, _source_path = _flat(
        tmp_path, _message(LAYERS_HTML, LAYERS), delete_eml=True, embed_inline_images=True, strip_tracking_pixels=False,
    )
    assert all(markdown.count(_uri(payload)) == 1 for payload in LAYERS.values())
    assert "cdn.example" not in markdown and "CONCEALED" not in markdown
    assert PIXEL in markdown


@pytest.mark.parametrize(
    ("payload", "subtype"), [(b"<svg></svg>", "svg+xml"), (b"not a png", "png")], ids=["media-type", "magic-bytes"],
)
def test_flat_delete_does_not_embed_a_refused_image(tmp_path: Path, payload: bytes, subtype: str) -> None:
    _result, markdown, _source_path = _flat(
        tmp_path, _message(LOGO_HTML, {"sig@x": payload}, subtype=subtype), delete_eml=True, embed_inline_images=True,
    )
    assert "data:" not in markdown
    assert "(cid:sig@x)" in markdown


def test_flat_delete_keeps_the_repeat_budget(tmp_path: Path) -> None:
    html = '<p>Hi</p><div class="gmail_signature">' + '<img src="cid:sig@x"> ' * (MAX_EMBEDDED_INLINE_IMAGE_REPEATS + 3) + "</div>"
    _result, markdown, _source_path = _flat(
        tmp_path, _message(html, {"sig@x": PNG}), delete_eml=True, embed_inline_images=True,
    )
    assert markdown.count(_uri(PNG)) == MAX_EMBEDDED_INLINE_IMAGE_REPEATS
    assert markdown.count("(cid:sig@x)") == 3


# --- surfaces that never delete ------------------------------------------------


def test_read_only_functions_ignore_delete_eml(tmp_path: Path) -> None:
    message = _message(LAYERS_HTML, LAYERS)
    source = _source(tmp_path, message)
    flagged = ConvertOptions(delete_eml=True, embed_inline_images=True)
    plain = ConvertOptions(embed_inline_images=True)

    result, markdown = render_eml_to_markdown(source, options=flagged)
    assert (result, markdown) == render_eml_to_markdown(source, options=plain)
    assert markdown is not None and "data:" not in markdown and "cid:" not in markdown
    assert result.attachments == []

    output = convert_bytes(bytes(message), options=flagged, include_attachment_payloads=True)
    assert output == convert_bytes(bytes(message), options=plain, include_attachment_payloads=True)
    assert output == convert_stream(io.BytesIO(bytes(message)), options=flagged, include_attachment_payloads=True)
    assert output.success and output.markdown is not None and "data:" not in output.markdown
    assert output.attachments == [] and output.attachment_parts == []
    assert source.read_bytes() == bytes(message)


def test_an_attached_message_is_not_affected_by_the_outer_flags(tmp_path: Path) -> None:
    outer = EmailMessage()
    outer["From"] = "outer@example.com"
    outer["Subject"] = "outer"
    outer.set_content("See the attached message.")
    outer.add_attachment(_message(LAYERS_HTML, LAYERS))

    # The outer message lists the attached message and its files, whatever is stripped inside.
    names = ["note.eml", "logo.png", "wrapped.png", "sibling.png"]
    texts = []
    for delete_eml in (False, True):
        result, text, _source_path = _flat(tmp_path, outer, delete_eml=delete_eml, embed_inline_images=True)
        assert result.attachments == names
        texts.append(text)
    for handling in ("copy", "delete"):
        _source_path, bundle, text, diagnostics = _bundle(tmp_path, outer, handling, embed_inline_images=True)
        assert [path.name for path in bundle.attachments] == names
        assert diagnostics["attachments"] == {"referenced": 4, "retained": 4}
        assert text is not None
        texts.append(text)

    bodies = {text.split("---\n", 2)[2] for text in texts}
    assert len(bodies) == 1
    (body,) = bodies
    assert "Hello." in body and "Attached message" in body
    assert "data:" not in body and "cid:" not in body and "cdn.example" not in body


# --- the image filter ----------------------------------------------------------


def test_filter_preserves_cid_images_only() -> None:
    stats = HiddenTextStats()
    html, stripped, remaining = filter_images_with_remaining_cids(
        LAYERS_HTML, strip_signature_images=True, strip_tracking_pixels=True, hidden_text_stats=stats,
        preserve_cid_images=True,
    )
    assert remaining == set(LAYERS)
    assert sorted(image.reference for image in stripped) == sorted(
        [REMOTE_LOGO, f"{REMOTE_LOGO}?1", f"{REMOTE_LOGO}?4", PIXEL]
    )
    assert "CONCEALED" not in html and stats.count
    assert html.count("cid:") == 3


def test_filter_preserves_cid_images_in_any_case_and_past_sibling_blocks() -> None:
    html = (
        '<div class="gmail_signature">Ann</div><img src="CID:a@x"><img src="https://cdn.example/a.png">'
        '<div><img src="cid:b@x"><img src="https://cdn.example/b.png"></div><img src="https://cdn.example/c.png">'
    )
    _html, stripped, remaining = filter_images_with_remaining_cids(
        html, strip_signature_images=True, strip_tracking_pixels=False, preserve_cid_images=True,
    )
    assert remaining == {"a@x", "b@x"}
    assert [image.reference for image in stripped] == [f"https://cdn.example/{name}.png" for name in "abc"]


_FOREIGN = "&lt;p&gt;LEAKED&lt;/p&gt;&lt;img src=&quot;https://track.example/x.gif&quot;&gt;"
_FOREIGN_BREAKOUT = "&lt;/style&gt;&lt;/template&gt;" + _FOREIGN


@pytest.mark.parametrize("options", [
    {}, {"strip_hidden_text": False}, {"strip_signature_images": False, "strip_tracking_pixels": False},
], ids=["default", "images-only", "hidden-text-only"])
@pytest.mark.parametrize("wrap", [
    "<svg>{}</svg>", "<math>{}</math>", "<svg><g>{}</g></svg>", "<svg><mi>{}</mi></svg>",
    "<math><svg><desc>{}</desc></svg></math>", "<math><annotation-xml><svg>{}</svg></annotation-xml></math>",
    "<math><mi><mglyph>{}</mglyph></mi></math>", "<math><mo><malignmark>{}</malignmark></mo></math>",
    "<math><mtext><mglyph>{}</mglyph></mtext></math>",
    "<template><svg>{}</svg></template>", "<template><math>{}</math></template>",
    "<svg><foreignObject><template><svg>{}</svg></template></foreignObject></svg>",
    "<svg><template>{}</template></svg>",
])
@pytest.mark.parametrize("tag", ["style", "script", "iframe", "xmp", "noembed", "noframes"])
def test_removing_something_never_revives_foreign_raw_text(
    tmp_path: Path, options: dict[str, bool], wrap: str, tag: str,
) -> None:
    """Serializing the filtered tree must not decode text no client shows into markup."""
    html = (
        f'<p>Hello</p><p hidden>x</p><img src="{PIXEL}" width="1" height="1">'
        + wrap.format(f"<{tag}>{_FOREIGN_BREAKOUT}</{tag}>")
    )
    _result, markdown, _source_path = _flat(tmp_path, _message(html, {}), **options)
    assert "Hello" in markdown
    assert "LEAKED" not in markdown and "track.example/x.gif" not in markdown


@pytest.mark.parametrize("url", [" CID:sig@x", "cid:sig@x ", "  cid: sig@x  "])
def test_whitespace_around_cid_matches_deletion_and_bundle_rules(tmp_path: Path, url: str) -> None:
    html = LOGO_HTML.replace("cid:sig@x", url)
    result, markdown, _source_path = _flat(
        tmp_path, _message(html, {"sig@x": PNG}), delete_eml=True, embed_inline_images=True,
    )
    assert result.attachments == ["sig.png"]
    assert _uri(PNG) in markdown

    link_html = f'<p><a href="cid:sig@x">link</a></p>{html}'
    copy_dir = tmp_path / "copy"
    copy_dir.mkdir()
    _src, copy_res, copy_md, _copy_diag = _bundle(
        copy_dir, _message(link_html, {"sig@x": PNG}), "copy", embed_inline_images=True,
    )
    assert copy_res.attachments == []
    assert copy_md is not None and _uri(PNG) not in copy_md

    del_dir = tmp_path / "del"
    del_dir.mkdir()
    _src2, del_res, del_md, _del_diag = _bundle(
        del_dir, _message(link_html, {"sig@x": PNG}), "delete", embed_inline_images=True,
    )
    assert [path.read_bytes() for path in del_res.attachments] == [PNG]
    assert del_md is not None and _uri(PNG) not in del_md


@pytest.mark.parametrize(
    ("width", "expected_stripped"),
    [
        ("4" * 4301, False),
        ("0" * 5000 + "200", True),
        ("0" * 5000 + "201", False),
        ("\u0660\u0662\u0660\u0660", True),  # Arabic-Indic 0200
        ("\u0660\u0662\u0660\u0661", False),  # Arabic-Indic 0201
        ("\uff10" * 5000 + "200", True),  # Fullwidth leading zeros + 200
        ("\uff10" * 5000 + "201", False),  # Fullwidth leading zeros + 201
    ],
)
def test_huge_image_dimension_attribute_does_not_fail_conversion(width: str, expected_stripped: bool) -> None:
    raw = f'Content-Type: text/html\n\n<p>Hello</p><img src="https://cdn.example/logo.png" width="{width}">'.encode()
    output = convert_bytes(raw)
    assert output.success and output.markdown is not None
    assert "Hello" in output.markdown
    assert ("cdn.example/logo.png" not in output.markdown) is expected_stripped


def test_opt_out_head_title_behavior_is_consistent_with_or_without_stripped_pixel(tmp_path: Path) -> None:
    base = "<html><head><title>HEAD_TITLE</title></head><body><p>Hello</p></body></html>"
    with_pixel = base.replace("</p>", f'</p><img src="{PIXEL}" width="1" height="1">')

    # With hidden-text stripping off, unrelated pixel removal must not change <title> handling.
    _r1, md_plain, _s1 = _flat(tmp_path, _message(base, {}), strip_hidden_text=False)
    _r2, md_pixel, _s2 = _flat(tmp_path, _message(with_pixel, {}), strip_hidden_text=False)
    assert md_plain == md_pixel and "HEAD_TITLE" in md_plain

    # With default hidden-text stripping on, <title> is always removed.
    _r3, md_def_plain, _s3 = _flat(tmp_path, _message(base, {}))
    _r4, md_def_pixel, _s4 = _flat(tmp_path, _message(with_pixel, {}))
    assert md_def_plain == md_def_pixel and "HEAD_TITLE" not in md_def_plain


def test_filter_returns_html_it_did_not_change_as_given() -> None:
    html = "<p>Hello</p><pre>\n\n  code</pre>"
    for stats in (None, HiddenTextStats()):
        assert filter_images_with_remaining_cids(
            html, strip_signature_images=True, strip_tracking_pixels=True, hidden_text_stats=stats,
        ) == (html, [], set())


def test_convert_to_bundle_delete_returns_the_retained_files(tmp_path: Path) -> None:
    source = _source(tmp_path, _message(LOGO_HTML, {"sig@x": PNG}))
    result = convert_to_bundle(source, bundle_root=tmp_path / "cabinet", source_handling="delete")
    assert result.success and not source.exists()
    assert [path.name for path in result.attachments] == ["sig.png"]
