"""MIME body isolation and attachment fidelity across parsing and bundle writing."""

from __future__ import annotations

import base64
import binascii
import time
from collections import Counter
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import quote

import pytest
import yaml

from dead_letter.core import ConvertOptions
from dead_letter.core._pipeline import convert_to_bundle_with_diagnostics
from dead_letter.core.mime import parse_eml_bytes


def _multipart(*parts: bytes, subtype: str = "mixed") -> bytes:
    return (
        b"From: sender@example.org\r\nSubject: Cover\r\n"
        + f"Content-Type: multipart/{subtype}; boundary=outside\r\n\r\n".encode()
        + b"".join(b"--outside\r\n" + part + b"\r\n" for part in parts)
        + b"--outside--\r\n"
    )


_COVER = b"Content-Type: text/plain\r\n\r\nCover note."
_ICS = (
    b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:synthetic\r\n"
    b"SUMMARY:Planning\r\nEND:VEVENT\r\nEND:VCALENDAR"
)


def _bundle(tmp_path, raw, *, handling="copy", options=None):
    src = tmp_path / "cover.eml"
    src.write_bytes(raw)
    result, diag = convert_to_bundle_with_diagnostics(
        src,
        bundle_root=tmp_path / "out",
        source_handling=handling,
        options=options,
    )
    assert result.success, result.error
    _, front, body = result.markdown.read_text().split("---\n", 2)
    return result, diag, yaml.safe_load(front), body.strip()


@pytest.mark.parametrize("subtype", ["html", "plain"])
def test_named_inline_text_is_only_an_attachment(tmp_path, subtype):
    raw = _multipart(
        _COVER,
        (
            f'Content-Type: text/{subtype}\r\nContent-Disposition: inline; filename="note"\r\n\r\n'
            "Attached text"
        ).encode(),
    )
    result, _, _, body = _bundle(tmp_path, raw)
    assert body == "Cover note."
    assert [(p.name, p.read_bytes()) for p in result.attachments] == [
        ("note", b"Attached text")
    ]


@pytest.mark.parametrize(("wire", "expected"), [(b"YQ", b"a"), (b"YW I!", b"ab")])
def test_recoverable_base64_is_written_before_source_deletion(tmp_path, wire, expected):
    raw = _multipart(
        _COVER,
        b"Content-Type: application/octet-stream\r\n"
        b"Content-Disposition: attachment; filename=file.bin\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\n" + wire,
    )
    result, diag, _, _ = _bundle(tmp_path, raw, handling="delete")
    assert [p.read_bytes() for p in result.attachments] == [expected]
    assert diag["attachments"] == {"referenced": 1, "retained": 1}
    assert not result.source.exists()


@pytest.mark.parametrize("handling", ["delete", "copy"])
def test_undecodable_attachment_is_reported(tmp_path, handling):
    part = (
        b"Content-Type: application/octet-stream\r\n"
        b"Content-Disposition: attachment; filename=file.bin\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\n"
    )
    result, diag, front, _ = _bundle(
        tmp_path, _multipart(_COVER, part + b"A", part + b"Yg=="), handling=handling
    )
    assert [(p.name, p.read_bytes()) for p in result.attachments] == [
        ("file.bin", b"b")
    ]
    assert diag["attachments"] == {"referenced": 2, "retained": 1}
    codes = {w["code"] for w in diag["warnings"]}
    assert "mime_defect" in codes
    assert ("attachment_discarded_with_source_deleted" in codes) == (
        handling == "delete"
    )
    assert front["attachments"] == ["file.bin"]


@pytest.mark.parametrize("ctype", ["text/calendar", "application/ics"])
def test_unnamed_alternative_calendar_is_saved_with_optional_summary(tmp_path, ctype):
    calendar = f"Content-Type: {ctype}; method=REQUEST\r\n\r\n".encode() + _ICS
    raw = _multipart(_COVER, calendar, subtype="alternative")
    for enabled in (True, False):
        result, _, front, body = _bundle(
            tmp_path, raw, options=ConvertOptions(no_calendar_summary=not enabled)
        )
        assert body == "Cover note."
        assert front.get("calendar") == (["Planning"] if enabled else None)
        assert len(result.attachments) == 1
        assert result.attachments[0].suffix == ".ics"
        assert result.attachments[0].read_bytes() == _ICS
    assert not parse_eml_bytes(calendar, source="standalone.eml").text_body


@pytest.mark.parametrize("stem", ["a" * 280, "文" * 110])
def test_overlong_duplicate_filenames_fit_and_keep_extension(tmp_path, stem):
    part = (
        "Content-Type: application/pdf\r\n"
        "Content-Disposition: attachment; filename*=utf-8''"
        + quote(stem + ".pdf")
        + "\r\n\r\n"
    ).encode()
    result, _, _, _ = _bundle(
        tmp_path, _multipart(_COVER, part + b"one", part + b"two")
    )
    first, second = result.attachments
    assert len(first.name.encode()) <= 240
    assert stem.startswith(first.stem)
    assert first.suffix == ".pdf"
    assert second.name == first.stem + "-2.pdf"
    assert [first.read_bytes(), second.read_bytes()] == [b"one", b"two"]


@pytest.mark.parametrize("charset", ["undefined", "idna", "unknown-test-codec"])
def test_unusable_body_charset_preserves_utf8_with_replacement(tmp_path, charset):
    part = (
        f"Content-Type: text/plain; charset={charset}\r\n\r\n".encode()
        + b"caf\xc3\xa9 \xff"
    )
    raw = _multipart(part, b"Content-Type: text/html\r\n\r\n<p>Second part</p>")
    _, _, _, body = _bundle(tmp_path, raw)
    assert "café \ufffd" in body
    assert "Second part" in body


@pytest.mark.parametrize("ctype", ["message/global", "message/rfc822"])
@pytest.mark.parametrize("encoding", ["7bit", "8bit", "base64", "quoted-printable"])
def test_forwarded_message_preserves_mixed_line_endings_headers_and_body(
    tmp_path, ctype, encoding
):
    subject = b"Forward" if encoding == "7bit" else "Réunion".encode()
    inner = (
        b"From: reader@example.org\r\nSubject: " + subject + b"\n"
        b"\tfolded\r\nContent-Type: text/plain\r\n\r\nForwarded text\n"
    )
    wire = {
        "base64": base64.b64encode,
        "quoted-printable": lambda data: binascii.b2a_qp(data, istext=False),
    }.get(encoding, bytes)(inner)
    part = (
        f"Content-Type: {ctype}\r\nContent-Transfer-Encoding: {encoding}\r\n\r\n".encode()
        + wire
    )
    result, _, _, body = _bundle(tmp_path, _multipart(_COVER, part))
    assert [p.read_bytes() for p in result.attachments] == [inner]
    cover, forwarded = body.split("## Attached message", 1)
    assert cover.strip() == "Cover note."
    assert "Forwarded text" in forwarded


@pytest.mark.parametrize("embed", [False, True])
def test_generated_names_repeat_and_referenced_inline_image_resolves(
    tmp_path: Path, embed: bool
):
    raw = _multipart(
        b'Content-Type: text/html\r\n\r\n<img alt="Chart" src="cid:plot@example.org">',
        b"Content-Type: application/pdf\r\nContent-Disposition: attachment\r\n\r\n%PDF",
        b"Content-Type: image/png\r\nContent-Disposition: inline\r\nContent-ID: <plot@example.org>\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\niVBORw0KGgo=",
        b"Content-Type: application/x-example\r\nContent-Disposition: attachment\r\n\r\nexample",
    )
    names = []
    for _ in range(2):
        result, diag, front, body = _bundle(
            tmp_path,
            raw,
            options=ConvertOptions(
                embed_inline_images=embed,
                strip_signature_images=True,
            ),
        )
        names.append([p.name for p in result.attachments])
        assert [p.suffix for p in result.attachments] == [".pdf", ".png", ".bin"]
        assert front["attachments"] == names[-1]
        assert diag["attachments"]["retained"] == 3
        assert result.attachments[1].read_bytes() == b"\x89PNG\r\n\x1a\n"
        assert (
            "data:image/png;base64,iVBORw0KGgo=" if embed else "cid:plot@example.org"
        ) in body
    assert names[0] == names[1]


def test_standalone_idna_text_uses_utf8_even_for_valid_punycode():
    raw = (
        b"Content-Type: text/plain; charset=idna\r\nContent-Transfer-Encoding: base64\r\n\r\n"
        + base64.b64encode(b"xn--caf-dma")
    )
    assert parse_eml_bytes(raw, source="standalone.eml").text_body == "xn--caf-dma"


def test_failed_base64_calendar_is_counted_when_neither_parser_lists_it(tmp_path):
    raw = _multipart(
        _COVER,
        b"Content-Type: text/calendar\r\nContent-Transfer-Encoding: base64\r\n\r\nQ",
        subtype="alternative",
    )
    result, diag, front, _ = _bundle(tmp_path, raw)
    assert not result.attachments
    assert not front["attachments"]
    assert "calendar" not in front
    assert diag["attachments"] == {"referenced": 1, "retained": 0}
    assert "mime_defect" in {w["code"] for w in diag["warnings"]}


@pytest.mark.parametrize("ctype", ["message/global", "message/rfc822"])
def test_no_disposition_forward_is_inserted_in_mime_order(tmp_path, ctype):
    part = f"Content-Type: {ctype}\r\n\r\n".encode() + b"Subject: Nested\r\n\r\nText"
    attachment = (
        b"Content-Type: application/pdf\r\nContent-Disposition: attachment; filename="
    )
    raw = _multipart(
        _COVER, attachment + b"a.pdf\r\n\r\na", part, attachment + b"b.pdf\r\n\r\nb"
    )
    result, _, _, _ = _bundle(tmp_path, raw)
    assert [p.name for p in result.attachments] == ["a.pdf", "nested.eml", "b.pdf"]


@pytest.mark.parametrize(
    "subtype",
    [
        "delivery-status",
        "disposition-notification",
        "external-body",
        "partial",
        "news",
        "global-headers",
        "x-example",
    ],
)
def test_other_message_types_are_attachments_only_under_their_declared_name(
    subtype,
):
    # Issue #381: no message/* part contributes to the outer body. The part
    # keeps its declared filename and its exact bytes as an attachment.
    payload = b"Subject: Part\r\n\r\nInner text"
    part = (
        f"Content-Type: message/{subtype}\r\n"
        'Content-Disposition: attachment; filename="original.msg"\r\n\r\n'
    ).encode() + payload
    parsed = parse_eml_bytes(_multipart(_COVER, part), source="report.eml")
    assert parsed.text_body.splitlines() == ["Cover note."]
    assert parsed.attachments == ["original.msg"]
    assert [(p.filename, p.content_type, p.payload) for p in parsed.attachment_parts] == [
        ("original.msg", f"message/{subtype}", payload)
    ]
    assert parsed.embedded_messages == []


@pytest.mark.parametrize(
    ("wire", "expected", "discarded_tail"),
    [
        (b"QUI=\r\nQ0Q=\r\nRUY=", b"ABCDEF", False),
        (b"QUJD\r\n==\r\n-- sig", b"ABC", True),
        (b"QUI=\r\nQ0Q=\r\n-- sig", b"ABCD", True),
    ],
)
def test_padded_chunks_and_trailing_text(tmp_path, wire, expected, discarded_tail):
    part = (
        b"Content-Type: application/octet-stream\r\nContent-Disposition: attachment; filename=part.bin\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\n" + wire
    )
    result, diag, _, _ = _bundle(tmp_path, _multipart(_COVER, part))
    assert [p.read_bytes() for p in result.attachments] == [expected]
    assert diag["attachments"] == {"referenced": 1, "retained": 1}
    assert (
        any(
            w["code"] == "mime_defect" and "part.bin" in w["message"]
            for w in diag["warnings"]
        )
        == discarded_tail
    )


def test_many_short_padded_chunks_decode_without_recursion():
    from dead_letter.core.attachments import decode_mime_base64

    count = 100_000
    assert decode_mime_base64(b"YQ==\r\n" * count) == b"a" * count


def _divergent_multipart(declaration, boundary, *parts):
    return (
        b"Content-Type: multipart/mixed; boundary="
        + declaration
        + b"\r\n\r\n"
        + b"".join(b"--" + boundary + b"\r\n" + part + b"\r\n" for part in parts)
        + b"--"
        + boundary
        + b"--"
    )


def _pdf_part(name, payload):
    return (
        b"Content-Type: application/pdf\r\nContent-Disposition: attachment; filename="
        + name
        + b"\r\n\r\n"
        + payload
    )


@pytest.mark.parametrize(
    ("declaration", "boundary"), [(b"C D", b"C D"), (b'"C\xe9"', b"C\xe9")]
)
def test_divergent_mime_trees_preserve_files_and_raw_forward(
    tmp_path, declaration, boundary
):
    inner = b"From: reader@example.org\r\nSubject: fw\r\n\r\nForwarded."
    raw = _multipart(
        _COVER,
        _divergent_multipart(
            declaration,
            boundary,
            _pdf_part(b"one.pdf", b"ONE"),
            _pdf_part(b"two.pdf", b"TWO"),
        ),
        b"Content-Type: message/rfc822\r\n\r\n" + inner,
        b"Content-Type: application/zip\r\nContent-Disposition: attachment\r\n\r\nZIP",
    )
    result, diag, front, _ = _bundle(tmp_path, raw)
    assert [p.read_bytes() for p in result.attachments] == [
        b"ONE",
        b"TWO",
        b"ZIP",
        inner,
    ]
    assert front["attachments"] == [p.name for p in result.attachments]
    assert front["attachments"][:2] == ["one.pdf", "two.pdf"]
    assert result.attachments[2].suffix == ".zip"
    assert result.attachments[3].name == "fw.eml"
    assert diag["attachments"] == {"referenced": 4, "retained": 4}


def test_divergent_calendar_and_later_pdf_are_both_retained(tmp_path):
    raw = _multipart(
        _COVER,
        _divergent_multipart(
            b"C D", b"C D", _pdf_part(b"one.pdf", b"ONE"), _pdf_part(b"two.pdf", b"TWO")
        ),
        b"Content-Type: text/calendar\r\n\r\n" + _ICS,
        _pdf_part(b"tail.pdf", b"TAIL"),
    )
    result, diag, front, _ = _bundle(tmp_path, raw)
    assert [p.read_bytes() for p in result.attachments] == [
        b"ONE",
        b"TWO",
        b"TAIL",
        _ICS,
    ]
    assert front["calendar"] == ["Planning"]
    assert diag["attachments"] == {"referenced": 4, "retained": 4}


def test_absent_mime_tree_preserves_named_unnamed_calendar_and_raw_forward(
    tmp_path, monkeypatch
):
    import mailparser

    monkeypatch.setattr(mailparser.MailParser, "mime_tree", "")
    inner = b"Subject: Nested\r\n\r\nExact bytes\r\n"
    raw = _multipart(
        _COVER,
        b"Content-Type: application/pdf\r\nContent-Disposition: attachment\r\n\r\nUNNAMED",
        _pdf_part(b"abcdefghij.txt", b"NAMED"),
        b'Content-Type: message/rfc822\r\nContent-Disposition: attachment; filename="forward.eml"\r\n\r\n'
        + inner,
        b'Content-Type: application/ics\r\nContent-Disposition: attachment; filename="event.ics"\r\n\r\n'
        + _ICS,
        b"Content-Type: text/calendar\r\n\r\n" + _ICS,
    )
    names = []
    for _ in range(2):
        result, diag, front, _ = _bundle(tmp_path, raw)
        assert [p.read_bytes() for p in result.attachments] == [
            b"UNNAMED",
            b"NAMED",
            inner,
            _ICS,
            _ICS,
        ]
        assert result.attachments[0].suffix == ".pdf"
        assert front["attachments"][1:4] == [
            "abcdefghij.txt",
            "forward.eml",
            "event.ics",
        ]
        assert len(front["calendar"]) >= 1
        assert diag["attachments"] == {"referenced": 5, "retained": 5}
        names.append(front["attachments"])
    assert names[0] == names[1]


@pytest.mark.parametrize(
    "declaration,boundary", [(b"C D", b"C D"), (b'"C\xe9"', b"C\xe9")]
)
def test_recovered_container_can_hold_an_unlisted_calendar_and_forward(
    tmp_path, declaration, boundary
):
    inner = b"Subject: Recovered\r\n\r\nExact forwarded body"
    raw = _multipart(
        _COVER,
        _divergent_multipart(
            declaration,
            boundary,
            b"Content-Type: text/calendar\r\n\r\n" + _ICS,
            b"Content-Type: message/rfc822\r\n\r\n" + inner,
        ),
    )
    result, diag, front, _ = _bundle(tmp_path, raw)
    assert sorted(p.read_bytes() for p in result.attachments) == sorted([inner, _ICS])
    assert front["calendar"] == ["Planning"]
    assert diag["attachments"] == {"referenced": 2, "retained": 2}


_PNG = b"\x89PNG\r\n\x1a\n" + bytes(64)


def _base64_part(headers: bytes, payload: bytes) -> bytes:
    return headers + b"Content-Transfer-Encoding: base64\r\n\r\n" + base64.b64encode(payload)


@pytest.mark.parametrize(
    ("headers", "expected_name"),
    [
        (b"Content-Type: image/png\r\nContent-Disposition: inline\r\n", "inline-3.png"),
        (b"Content-Type: image/png\r\n", "attachment-3.png"),
        (b"Content-Type: application/pdf\r\n", "attachment-3.pdf"),
        (b"Content-Type: application/pdf\r\nContent-Disposition: inline\r\n", "inline-3.pdf"),
        (b"Content-Type: application/octet-stream\r\n", "attachment-3.bin"),
        (b"Content-Type: audio/mpeg\r\n", "attachment-3.mp3"),
    ],
)
def test_unnamed_non_text_part_without_content_id_is_kept(tmp_path, headers, expected_name):
    raw = _multipart(_COVER, _base64_part(headers, _PNG))
    result, diag, front, body = _bundle(tmp_path, raw, handling="delete")
    assert body == "Cover note."
    assert [(p.name, p.read_bytes()) for p in result.attachments] == [(expected_name, _PNG)]
    assert front["attachments"] == [expected_name]
    assert diag["attachments"] == {"referenced": 1, "retained": 1}
    assert not result.source.exists()


def test_unnamed_parts_keep_body_alternatives_and_mime_order(tmp_path):
    alternative = (
        b"Content-Type: multipart/alternative; boundary=alt\r\n\r\n"
        b"--alt\r\nContent-Type: text/plain\r\n\r\nPlain cover.\r\n"
        b"--alt\r\nContent-Type: text/html\r\n\r\n<p>HTML cover.</p>\r\n"
        b"--alt--"
    )
    raw = _multipart(
        alternative,
        _base64_part(b"Content-Type: image/png\r\nContent-Disposition: inline\r\n", _PNG),
        _pdf_part(b"named.pdf", b"NAMED"),
        _base64_part(b"Content-Type: application/pdf\r\n", b"UNNAMED"),
    )
    result, diag, front, body = _bundle(
        tmp_path, raw, options=ConvertOptions(strip_tracking_pixels=True, strip_signature_images=True)
    )
    assert body == "HTML cover."
    assert [(p.name, p.read_bytes()) for p in result.attachments] == [
        ("inline-5.png", _PNG),
        ("named.pdf", b"NAMED"),
        ("attachment-7.pdf", b"UNNAMED"),
    ]
    assert front["attachments"] == ["inline-5.png", "named.pdf", "attachment-7.pdf"]
    assert diag["attachments"] == {"referenced": 3, "retained": 3}


def test_absent_mime_tree_keeps_each_unnamed_non_text_part_once(tmp_path, monkeypatch):
    import mailparser

    monkeypatch.setattr(mailparser.MailParser, "mime_tree", "")
    raw = _multipart(
        _COVER,
        _base64_part(b"Content-Type: image/png\r\n", _PNG),
        _pdf_part(b"named.pdf", b"NAMED"),
    )
    result, diag, front, body = _bundle(tmp_path, raw)
    assert body == "Cover note."
    assert sorted(p.read_bytes() for p in result.attachments) == sorted([_PNG, b"NAMED"])
    assert "named.pdf" in front["attachments"]
    assert diag["attachments"] == {"referenced": 2, "retained": 2}


_CSV = b"caf\xe9,b\r\n1,2"


def _alternative(*parts: bytes) -> bytes:
    return (
        b"Content-Type: multipart/alternative; boundary=alt\r\n\r\n"
        + b"".join(b"--alt\r\n" + part + b"\r\n" for part in parts)
        + b"--alt--"
    )


def _text_part(subtype: str, payload: bytes, extra: bytes = b"") -> bytes:
    return f"Content-Type: text/{subtype}; charset=iso-8859-1\r\n".encode() + extra + b"\r\n" + payload


@pytest.mark.parametrize("container", ["mixed", "related", "report", "x-unknown"])
@pytest.mark.parametrize(
    ("subtype", "extra", "expected_name"),
    [
        ("csv", b"", "attachment-3.csv"),
        ("csv", b"Content-Disposition: inline\r\n", "inline-3.csv"),
        ("vcard", b"", "attachment-3.vcf"),
        ("x-vcard", b"", "attachment-3.vcf"),
        ("markdown", b"", "attachment-3.md"),
        ("x-amp-html", b"", "amp-message.amp.html"),
        ("x-unknown-subtype", b"", "attachment-3.bin"),
    ],
)
def test_unnamed_text_part_is_kept_before_source_deletion(
    tmp_path, container, subtype, extra, expected_name
):
    raw = _multipart(_COVER, _text_part(subtype, _CSV, extra), subtype=container)
    result, diag, front, body = _bundle(tmp_path, raw, handling="delete")
    assert body == "Cover note."
    assert [(p.name, p.read_bytes()) for p in result.attachments] == [(expected_name, _CSV)]
    assert front["attachments"] == [expected_name]
    assert diag["attachments"] == {"referenced": 1, "retained": 1}
    assert diag["warnings"] == []
    assert not result.source.exists()


@pytest.mark.parametrize("encoding", ["base64", "quoted-printable"])
def test_unnamed_text_part_is_written_as_decoded_bytes(tmp_path, encoding):
    wire = base64.b64encode(_CSV) if encoding == "base64" else binascii.b2a_qp(_CSV, istext=False)
    header = f"Content-Transfer-Encoding: {encoding}\r\n".encode()
    result, _, _, _ = _bundle(tmp_path, _multipart(_COVER, _text_part("csv", wire, header)))
    assert [p.read_bytes() for p in result.attachments] == [_CSV]


@pytest.mark.parametrize("subtype", ["x-rendition", "watch-html", "enriched", "markdown", "csv", "x-new"])
@pytest.mark.parametrize("nested", [False, True])
def test_text_rendition_of_a_shown_body_stays_unlisted(tmp_path, subtype, nested):
    body_part = b"Content-Type: text/html\r\n\r\n<p>Cover note.</p>"
    if nested:
        body_part = (
            b"Content-Type: multipart/related; boundary=rel\r\n\r\n--rel\r\n" + body_part + b"\r\n--rel--"
        )
    raw = _multipart(_alternative(_text_part(subtype, b"RENDITION"), body_part))
    result, diag, front, body = _bundle(tmp_path, raw)
    assert body == "Cover note."
    assert result.attachments == []
    assert not front.get("attachments")
    assert diag["warnings"] == []


@pytest.mark.parametrize(
    "sibling",
    [
        b"Content-Type: image/png\r\n\r\nPNG",
        b"Content-Type: text/plain\r\nContent-Disposition: attachment; filename=a.txt\r\n\r\nfile",
        b"Content-Type: message/rfc822\r\n\r\nSubject: inner\r\n\r\nInner body",
    ],
)
def test_text_part_of_an_alternative_without_a_body_is_kept(tmp_path, sibling):
    raw = _multipart(_COVER, _alternative(sibling, _text_part("csv", _CSV)))
    result, _, _, _ = _bundle(tmp_path, raw)
    assert [p.read_bytes() for p in result.attachments if p.suffix == ".csv"] == [_CSV]


def test_text_part_nested_below_an_alternative_is_kept(tmp_path):
    related = (
        b"Content-Type: multipart/related; boundary=rel\r\n\r\n"
        b"--rel\r\nContent-Type: text/html\r\n\r\n<p>Cover note.</p>\r\n"
        b"--rel\r\n" + _text_part("csv", _CSV) + b"\r\n--rel--"
    )
    raw = _multipart(_alternative(b"Content-Type: text/plain\r\n\r\nCover note.", related))
    result, _, _, body = _bundle(tmp_path, raw)
    assert body == "Cover note."
    assert [(p.name, p.read_bytes()) for p in result.attachments] == [("attachment-6.csv", _CSV)]


_MD = _text_part("markdown", b"MDTEXT")
_CSV_TEXT = _text_part("csv", b"CSVTEXT")
_NAMED_PDF = b"Content-Type: application/pdf\r\nContent-Disposition: attachment; filename=a.pdf\r\n\r\nPDF"
_ROOT = b"From: sender@example.org\r\nSubject: Cover\r\n"


def _plain(text: bytes) -> bytes:
    return b"Content-Type: text/plain; charset=utf-8\r\n\r\n" + text


def _html(text: bytes) -> bytes:
    return b"Content-Type: text/html; charset=utf-8\r\n\r\n" + text


# The message, the texts its body shows, and its attachment names.
_TEXT_SHAPES = {
    # No plain or HTML body: the text is the body.
    "root markdown": (_ROOT + _MD, ["MDTEXT"], []),
    "root csv": (_ROOT + _CSV_TEXT, ["CSVTEXT"], []),
    "mixed markdown": (_multipart(_MD), ["MDTEXT"], []),
    "mixed markdown and pdf": (_multipart(_MD, _NAMED_PDF), ["MDTEXT"], ["a.pdf"]),
    "mixed markdown and csv": (_multipart(_MD, _CSV_TEXT), ["MDTEXT", "CSVTEXT"], []),
    "alternative without plain or html": (
        _multipart(_MD, _CSV_TEXT, subtype="alternative"), ["MDTEXT", "CSVTEXT"], [],
    ),
    # A zero-byte part is not a body.
    "mixed empty plain and csv": (_multipart(_plain(b""), _CSV_TEXT), ["CSVTEXT"], []),
    "mixed empty html and csv": (_multipart(_html(b""), _CSV_TEXT), ["CSVTEXT"], []),
    "alternative empty plain": (_multipart(_plain(b""), _MD, subtype="alternative"), ["MDTEXT"], []),
    # A blank part is the body, but nothing another part can be a rendition of.
    "mixed blank plain and csv": (_multipart(_plain(b"  "), _CSV_TEXT), [], ["attachment-3.csv"]),
    "alternative blank plain": (
        _multipart(_plain(b" \r\n \r\n"), _MD, subtype="alternative"), [], ["attachment-3.md"],
    ),
    "alternative no-break space": (
        _multipart(_plain(b"\xc2\xa0"), _MD, subtype="alternative"), [], ["attachment-3.md"],
    ),
    "alternative blank html": (
        _multipart(_html(b"<html><body></body></html>"), _MD, subtype="alternative"), [], ["attachment-3.md"],
    ),
    "alternative html without visible text": (
        _multipart(
            _html(b"<head><title>T</title></head><style>a</style><script>b</script><!--c-->&nbsp;"),
            _MD, subtype="alternative",
        ),
        [], ["attachment-3.md"],
    ),
    "alternative html image": (
        _multipart(_html(b"<img src='https://example.org/a.png'>"), _MD, subtype="alternative"), [], [],
    ),
    # Shown nowhere else, so listed.
    "mixed markdown and calendar": (
        _multipart(_MD, b"Content-Type: text/calendar\r\n\r\n" + _ICS), [], ["attachment-2.md", "attachment-3.ics"],
    ),
    "mixed csv and delivery report": (
        _multipart(_CSV_TEXT, b"Content-Type: message/delivery-status\r\n\r\nReporting-MTA: dns; x\r\n"),
        [], ["attachment-2.csv", "delivery-status.txt"],
    ),
    "mixed plain and csv": (_multipart(_plain(b"PLAIN"), _CSV_TEXT), ["PLAIN"], ["attachment-3.csv"]),
    "mixed html and csv": (_multipart(_html(b"<p>HTML</p>"), _CSV_TEXT), ["HTML"], ["attachment-3.csv"]),
}
_SHAPE_TEXTS = ("MDTEXT", "CSVTEXT", "PLAIN", "HTML")


@pytest.mark.parametrize("shape", _TEXT_SHAPES)
def test_unnamed_text_part_ends_in_exactly_one_place(tmp_path, shape):
    raw, shown, names = _TEXT_SHAPES[shape]
    result, _, _, body = _bundle(tmp_path, raw)
    assert [text for text in _SHAPE_TEXTS if text in body] == shown
    assert [path.name for path in result.attachments] == names


@pytest.mark.parametrize("shape", _TEXT_SHAPES)
def test_unnamed_text_part_of_an_attached_message_ends_in_exactly_one_place(tmp_path, shape):
    inner, shown, names = _TEXT_SHAPES[shape]
    inner = inner.replace(b"outside", b"inside")
    raw = _multipart(_plain(b"OUTER"), b"Content-Type: message/rfc822\r\n\r\n" + inner)
    result, _, _, body = _bundle(tmp_path, raw)
    assert [text for text in _SHAPE_TEXTS if text in body] == shown
    # The outer message lists the parts of the attached one at their own positions.
    suffixes = [path.suffix for path in result.attachments if path.name not in {"cover.eml", "delivery-status.txt"}]
    assert suffixes == [Path(name).suffix for name in names if name != "delivery-status.txt"]
    assert parse_eml_bytes(raw, source="outer.eml").embedded_messages[0].attachments == names


@pytest.mark.parametrize("subtype", ["mixed", "alternative"])
def test_other_texts_shown_as_body_are_one_blank_line_apart(tmp_path, subtype):
    raw = _multipart(
        _text_part("csv", b"a,b\r\n1,2\r\n\r\n"),
        _text_part("markdown", b"\r\nMDTEXT"),
        _text_part("x-vcard", b"BEGIN:VCARD\r\n"),
        subtype=subtype,
    )
    result, _, _, body = _bundle(tmp_path, raw)
    assert body == "a,b\n1,2\n\nMDTEXT\n\nBEGIN:VCARD"
    assert result.attachments == []


def test_one_other_text_is_the_whole_body(tmp_path):
    result, _, _, body = _bundle(tmp_path, _multipart(_text_part("csv", _CSV)))
    assert body == "café,b\n1,2"
    assert result.attachments == []


def test_other_texts_recovered_after_the_closing_boundary_are_one_blank_line_apart(tmp_path):
    raw = _multipart(_CSV_TEXT) + b"--outside\r\n" + _MD + b"\r\n--outside--\r\n"
    result, _, _, body = _bundle(tmp_path, raw)
    assert body == "CSVTEXT\n\nMDTEXT"
    assert result.attachments == []


def test_other_texts_of_an_attached_message_are_one_blank_line_apart(tmp_path):
    inner = _multipart(_CSV_TEXT, _MD).replace(b"outside", b"inside")
    raw = _multipart(_COVER, b"Content-Type: message/rfc822\r\n\r\n" + inner)
    _, _, _, body = _bundle(tmp_path, raw)
    assert body.endswith("\n\nCSVTEXT\n\nMDTEXT")


_PDF_BYTES = b"%PDF-1.4\n%\xc4\xe5\xf2\xe5"


def _late(*parts: bytes, late: list[bytes], subtype: str = "mixed") -> bytes:
    """A message with the parts of ``late`` after its closing boundary."""
    return _multipart(*parts, subtype=subtype) + b"".join(
        b"--outside\r\n" + part + b"\r\n" for part in late
    ) + b"--outside--\r\n"


def _bare_part(content_type: str, payload: bytes, extra: bytes = b"") -> bytes:
    """An unnamed base64 part."""
    return _base64_part(f"Content-Type: {content_type}\r\n".encode() + extra, payload)


@pytest.mark.parametrize("disposition", [b"", b"Content-Disposition: inline\r\n"])
@pytest.mark.parametrize(
    ("content_type", "payload"),
    [
        ("application/pdf", _PDF_BYTES),
        ("image/png", _PNG),
        ("application/octet-stream", b"\x00\x01\x02\xff"),
        # Valid UTF-8, but not text.
        ("application/octet-stream", b"a\x00b"),
        ("application/octet-stream", b"a\x1bb"),
        ("application/octet-stream", b"a\x7fb"),
        # C1 controls in the declared charset, and bytes it does not define.
        ("application/xml; charset=iso-8859-1", b"<a>\x92</a>"),
        ("application/xml; charset=us-ascii", b"<a>caf\xe9</a>"),
        ("application/xml; charset=x-unknown", b"<a>caf\xe9</a>"),
    ],
)
@pytest.mark.parametrize("root", [True, False])
def test_part_that_is_not_readable_text_is_only_an_attachment(tmp_path, content_type, payload, disposition, root):
    part = _bare_part(content_type, payload, disposition)
    result, diag, front, body = _bundle(tmp_path, _ROOT + part if root else _multipart(part))
    assert body == ""
    assert [path.read_bytes() for path in result.attachments] == [payload]
    assert front["attachments"] == [path.name for path in result.attachments]
    assert diag["attachments"] == {"referenced": 1, "retained": 1}


@pytest.mark.parametrize("root", [True, False])
@pytest.mark.parametrize(
    ("content_type", "payload", "shown"),
    [
        ("application/json", b'{"a":\t1}', '{"a":\t1}'),
        ("application/json", "{\"a\": \"é\"}".encode(), '{"a": "é"}'),
        ("application/xhtml+xml", b"<p>hello</p>", "&lt;p&gt;hello&lt;/p&gt;"),
        ("application/xml; charset=iso-8859-1", b"<a>caf\xe9</a>", "&lt;a&gt;café&lt;/a&gt;"),
        ("application/json; charset=x-unknown", "é".encode(), "é"),
        ("application/json; charset=hex", b"abc", "abc"),
        ("application/json; charset=punycode", b"abc-", "abc-"),
        ("application/json; charset=IDNA", b"xn--caf-dma", "xn--caf-dma"),
        ("application/xml; charset=undefined", b"<a>b</a>", "&lt;a&gt;b&lt;/a&gt;"),
    ],
)
def test_readable_part_is_shown_and_attached(tmp_path, content_type, payload, shown, root):
    part = _bare_part(content_type, payload)
    result, _, _, body = _bundle(tmp_path, _ROOT + part if root else _multipart(part))
    assert body == shown
    assert [path.read_bytes() for path in result.attachments] == [payload]


def test_readable_part_sent_unencoded_is_decoded_with_its_charset(tmp_path):
    raw = _ROOT + b"Content-Type: application/xml; charset=iso-2022-jp\r\n\r\n" + "日本".encode("iso-2022-jp")
    result, _, _, body = _bundle(tmp_path, raw)
    assert body == "日本"
    assert [path.read_bytes() for path in result.attachments] == ["日本".encode("iso-2022-jp")]


def test_only_the_readable_parts_of_a_message_are_its_body(tmp_path):
    raw = _multipart(
        _bare_part("application/pdf", _PDF_BYTES),
        _CSV_TEXT,
        _bare_part("image/png", _PNG),
        _bare_part("application/json", b"{}"),
    )
    result, _, _, body = _bundle(tmp_path, raw)
    assert body == "CSVTEXT\n\n{}"
    assert [(path.name, path.read_bytes()) for path in result.attachments] == [
        ("attachment-2.pdf", _PDF_BYTES), ("attachment-4.png", _PNG), ("attachment-5.json", b"{}"),
    ]


def test_unreadable_text_part_is_still_the_body(tmp_path):
    result, _, _, body = _bundle(tmp_path, _multipart(_bare_part("text/csv", b"a\x00\xff")))
    assert body.startswith("a")
    assert result.attachments == []


@pytest.mark.parametrize("copies", [1, 2])
def test_unreadable_part_of_an_attached_message_is_only_an_attachment(tmp_path, copies):
    inner = _multipart(_CSV_TEXT, _bare_part("application/pdf", _PDF_BYTES)).replace(b"outside", b"inside")
    raw = _multipart(_COVER, *[b"Content-Type: message/rfc822\r\n\r\n" + inner] * copies)
    result, _, _, body = _bundle(tmp_path, raw)
    assert body.count("CSVTEXT") == copies
    assert "%PDF" not in body
    assert [path.read_bytes() for path in result.attachments if path.suffix == ".pdf"] == [_PDF_BYTES] * copies


def test_unreadable_part_two_attached_messages_deep_is_only_an_attachment(tmp_path):
    raw = _ROOT + _bare_part("application/pdf", _PDF_BYTES)
    for level in range(2):
        raw = _multipart(_COVER, b"Content-Type: message/rfc822\r\n\r\n" + raw)
        raw = raw.replace(b"outside", f"level{level}".encode())
    result, _, _, body = _bundle(tmp_path, raw)
    assert "%PDF" not in body
    assert [path.read_bytes() for path in result.attachments if path.suffix == ".pdf"] == [_PDF_BYTES]


def _forwarded_pdf(subject: bytes, *, encoded: bool = False) -> bytes:
    inner = b"From: sender@example.org\r\nSubject: " + subject + b"\r\n" + _bare_part("application/pdf", _PDF_BYTES)
    if encoded:
        return _bare_part("message/rfc822", inner)
    return b"Content-Type: message/rfc822\r\n\r\n" + inner


def _sections(body: str) -> dict[str, str]:
    """The text below each attached message heading, by subject."""
    found = {}
    for section in body.split("## Attached message from sender@example.org — ")[1:]:
        subject, _, text = section.partition("\n")
        found[subject] = text.strip()
    return found


@pytest.mark.parametrize("encoded_first", [True, False])
@pytest.mark.parametrize("nested", [True, False])
def test_base64_forward_does_not_use_the_listed_part_of_another_forward(tmp_path, encoded_first, nested):
    encoded = _forwarded_pdf(b"encoded", encoded=True)
    if nested:
        # The forward inside the base64 one is not encoded itself.
        middle = _multipart(_plain(b"MIDDLE"), _forwarded_pdf(b"encoded")).replace(b"outside", b"middle")
        encoded = _bare_part("message/rfc822", middle)
    forwards = [encoded, _forwarded_pdf(b"normal")]
    raw = _multipart(_COVER, *forwards if encoded_first else reversed(forwards))
    result, _, _, body = _bundle(tmp_path, raw)
    sections = _sections(body)
    assert sections["normal"] == ""
    assert sections["encoded"].startswith("%PDF")
    assert [path.read_bytes() for path in result.attachments if path.suffix == ".pdf"] == [_PDF_BYTES]


@pytest.mark.parametrize("late_first", [True, False])
def test_forward_after_the_closing_boundary_does_not_use_the_listed_part_of_another_forward(tmp_path, late_first):
    late = b"--outside\r\n" + _forwarded_pdf(b"late") + b"\r\n--outside--\r\n"
    if late_first:
        first = (_multipart(_plain(b"FIRST")) + late).replace(b"outside", b"first")
        raw = _multipart(_COVER, b"Content-Type: message/rfc822\r\n\r\n" + first, _forwarded_pdf(b"normal"))
    else:
        raw = _multipart(_COVER, _forwarded_pdf(b"normal")) + late
    result, _, _, body = _bundle(tmp_path, raw)
    sections = _sections(body)
    assert sections["normal"] == ""
    assert sections["late"].startswith("%PDF")
    assert [path.read_bytes() for path in result.attachments if path.suffix == ".pdf"] == [_PDF_BYTES]


def _count_part_decodes(monkeypatch) -> Counter[tuple[int, str]]:
    """Payload decodes of the parts this package parsed itself, by part and type, without text parts."""
    original = EmailMessage.get_payload
    seen: list[EmailMessage] = []
    calls: Counter[tuple[int, str]] = Counter()

    def spy(self, i=None, decode=False):
        if decode and type(self) is EmailMessage and self.get_content_maintype() != "text":
            seen.append(self)  # Keeps the id from being reused.
            calls[id(self), self.get_content_type()] += 1
        return original(self, i, decode)

    monkeypatch.setattr(EmailMessage, "get_payload", spy)
    return calls


def _parse_names_only(raw: bytes):
    return parse_eml_bytes(
        raw, source="outer.eml", include_attachment_payloads=False,
        include_inline_data_uris=False, include_calendar_parts=False,
    )


@pytest.mark.parametrize("text", [_plain(b"INNER"), _html(b"<p>INNER</p>")])
def test_parts_of_forwards_with_a_body_are_not_decoded(monkeypatch, text):
    inner = _multipart(
        text, _bare_part("application/pdf", _PDF_BYTES), _bare_part("application/ics", _ICS),
    ).replace(b"outside", b"inside")
    raw = _multipart(_COVER, *[b"Content-Type: message/rfc822\r\n\r\n" + inner] * 2)
    calls = _count_part_decodes(monkeypatch)
    parsed = _parse_names_only(raw)
    assert [Path(name).suffix for name in parsed.attachments] == [".eml", ".pdf", ".ics"] * 2
    assert calls == {}


def test_listed_parts_are_decoded_once_and_never_for_calendars(monkeypatch):
    with_calendar = _multipart(
        _plain(b"INNER"), _bare_part("application/ics", _ICS),
    ).replace(b"outside", b"inside")
    raw = _multipart(
        _COVER, _forwarded_pdf(b"one"), b"Content-Type: message/rfc822\r\n\r\n" + with_calendar, _forwarded_pdf(b"two"),
    )
    calls = _count_part_decodes(monkeypatch)
    parsed = _parse_names_only(raw)
    assert [embedded.text_body.strip() for embedded in parsed.embedded_messages] == ["", "INNER", ""]
    # Each PDF once as listed by the outer message, and once in its own forward.
    assert [(kind, count) for (_, kind), count in calls.items()] == [("application/pdf", 1)] * 4


@pytest.mark.parametrize(
    ("payload", "kept"),
    [
        (b"a\tb\tc\r\n1\t2\t\r\n", "a\tb\tc\r\n1\t2\t"),
        (b"a\tb\tc\n1\t2\t\n", "a\tb\tc\n1\t2\t"),
        (b"a,b  ", "a,b  "),
        (b"a,b  \r\n \t\r\n\r\n", "a,b  "),
        (b"\r\n \t\r\n\t  a\tb\r\n c \r\n", "\t  a\tb\r\n c "),
        (b"a\r\n\r\nb\t\n\n", "a\r\n\r\nb\t"),
    ],
)
def test_joined_other_texts_keep_the_whitespace_of_content_lines(payload, kept):
    part = _bare_part("text/tab-separated-values", payload)
    blank = _bare_part("text/csv", b" \t\r\n")
    first = parse_eml_bytes(_multipart(part, blank, _CSV_TEXT), source="tsv.eml")
    assert first.text_body == kept + "\n\nCSVTEXT"
    last = parse_eml_bytes(_multipart(_CSV_TEXT, part), source="tsv.eml")
    assert last.text_body == "CSVTEXT\n\n" + kept


@pytest.mark.parametrize("encoding", ["", "quoted-printable", "base64", "x-uuencode"])
def test_attachment_bytes_match_the_written_attachment(encoding):
    from email import message_from_bytes, policy

    from dead_letter.core.mime import _attachment_bytes, _encode_stdlib_part_payload

    data = b"<a>x=\r\ny</a>"
    wire = {
        "": data,
        "quoted-printable": binascii.b2a_qp(data, istext=False),
        "base64": base64.b64encode(data),
        "x-uuencode": b"begin 644 a\n" + binascii.b2a_uu(data) + b"`\nend\n",
    }[encoding]
    header = f"Content-Transfer-Encoding: {encoding}\r\n".encode() if encoding else b""
    part = message_from_bytes(b"Content-Type: application/xml\r\n" + header + b"\r\n" + wire, policy=policy.default)
    written = _encode_stdlib_part_payload(part, charset="utf-8")
    assert _attachment_bytes(part) == base64.b64decode(written) == data


def test_unreadable_part_that_is_not_listed_stays_in_the_body(tmp_path):
    pdf = _bare_part("application/pdf", _PDF_BYTES)
    shapes = {
        # The outer message lists no parts of a base64 forward.
        "encoded": _multipart(_COVER, _bare_part("message/rfc822", _ROOT + pdf)),
        # Nor any part of a forward that exists only after the closing boundary.
        "late forward": _late(_COVER, late=[b"Content-Type: message/rfc822\r\n\r\n" + _ROOT + pdf]),
        # Nor any part after the closing boundary of a forward.
        "late in a forward": _multipart(
            _COVER, b"Content-Type: message/rfc822\r\n\r\n" + _late(_CSV_TEXT, late=[pdf]).replace(b"outside", b"inside"),
        ),
        # The payload cannot be decoded, so no file is written.
        "undecodable": _ROOT + b"Content-Type: application/pdf\r\nContent-Transfer-Encoding: base64\r\n\r\nJVBER",
    }
    for name, raw in shapes.items():
        (tmp_path / name).mkdir()
        result, _, _, body = _bundle(tmp_path / name, raw)
        assert ("JVBER" if name == "undecodable" else "%PDF") in body, name
        assert [path for path in result.attachments if path.suffix == ".pdf"] == [], name


def test_unreadable_part_is_left_out_beside_text_recovered_after_the_closing_boundary(tmp_path):
    raw = (
        _multipart(_bare_part("application/pdf", _PDF_BYTES))
        + b"--outside\r\n" + _CSV_TEXT + b"\r\n--outside--\r\n"
    )
    result, _, _, body = _bundle(tmp_path, raw)
    assert body == "CSVTEXT"
    assert [path.read_bytes() for path in result.attachments] == [_PDF_BYTES]


def test_other_texts_are_all_shown_when_they_cannot_be_matched_to_parts(tmp_path, monkeypatch):
    import mailparser

    monkeypatch.setattr(mailparser.MailParser, "mime_tree", "")
    raw = _multipart(_CSV_TEXT, _bare_part("application/pdf", _PDF_BYTES))
    result, _, _, body = _bundle(tmp_path, raw)
    assert body.startswith("CSVTEXT\n\n%PDF-1.4")
    assert [path.read_bytes() for path in result.attachments] == [_PDF_BYTES]


@pytest.mark.parametrize("subtype", ["plain", "csv"])
def test_delimiter_line_written_by_the_sender_is_kept(tmp_path, subtype):
    text = b"before\r\n--- mail_boundary ---\r\nafter"
    _, _, _, body = _bundle(tmp_path, _multipart(_text_part(subtype, text)))
    assert body == "before\n--- mail_boundary ---\nafter"


def test_text_shown_in_an_attached_message_does_not_hide_the_same_outer_part(tmp_path):
    raw = _multipart(
        _COVER, _CSV_TEXT, b"Content-Type: message/rfc822\r\n\r\n" + _ROOT + _CSV_TEXT,
    )
    result, _, _, _ = _bundle(tmp_path, raw)
    assert [path.name for path in result.attachments] == ["attachment-3.csv", "cover.eml"]


def test_text_of_an_attached_message_too_deep_to_render_is_listed():
    raw = _ROOT + _MD
    for level in range(4):
        raw = raw.replace(b"outside", f"level{level}".encode())
        raw = _multipart(_COVER, b"Content-Type: message/rfc822\r\n\r\n" + raw)
    names = parse_eml_bytes(raw, source="deep.eml").attachments
    assert [name for name in names if name.endswith(".md")] == ["attachment-13.md"]


def test_deeply_nested_blank_html_is_checked_quickly():
    raw = _multipart(_html(b"<div>" * 20_000), _MD, subtype="alternative")
    started = time.perf_counter()
    parsed = parse_eml_bytes(raw, source="nested.eml")
    assert time.perf_counter() - started < 5
    assert parsed.attachments == ["attachment-3.md"]


@pytest.mark.parametrize("payloads", [True, False])
@pytest.mark.parametrize("has_tree", [True, False])
def test_unnamed_text_parts_are_listed_once_beside_other_parts(monkeypatch, payloads, has_tree):
    import mailparser

    if not has_tree:
        monkeypatch.setattr(mailparser.MailParser, "mime_tree", "")
    # mail-parser itself lists an unnamed text/rtf part, under a random name.
    raw = _multipart(
        _COVER,
        _text_part("csv", _CSV),
        _text_part("rtf", b"{rtf}"),
        _pdf_part(b"named.pdf", b"NAMED"),
        _text_part("csv", _CSV),
    )
    parsed = parse_eml_bytes(raw, source="mixed.eml", include_attachment_payloads=payloads)
    assert sorted(Path(name).suffix for name in parsed.attachments) == [".csv", ".csv", ".pdf", ".rtf"]
    assert parsed.defects == []


_LITERAL_WORD = "=?utf-8?b?aGlkZGVu?="


@pytest.mark.parametrize("ctype", ["application/pdf", "text/csv", "text/calendar", "message/rfc822", "message/partial"])
@pytest.mark.parametrize("header", ["Content-Disposition: attachment; filename", "X-Other: 1\r\nContent-Type: {}; name"])
@pytest.mark.parametrize("has_tree", [True, False])
def test_encoded_word_text_in_an_rfc2231_name_is_not_decoded(monkeypatch, ctype, header, has_tree):
    import mailparser

    if not has_tree:
        monkeypatch.setattr(mailparser.MailParser, "mime_tree", "")
    declared = "" if "Content-Type" in header else f"Content-Type: {ctype}\r\n"
    part = f"{declared}{header.format(ctype)}*=utf-8''{quote(_LITERAL_WORD + '.txt', safe='')}\r\n\r\n"
    body = b"Subject: inner\r\n\r\nx"
    parsed = parse_eml_bytes(_multipart(_COVER, part.encode() + body), source="names.eml")
    assert parsed.attachments == ["=_utf-8_b_aGlkZGVu_=.txt"]
    assert parsed.attachment_parts[0].payload == body


@pytest.mark.parametrize("ctype", ["application/pdf", "message/rfc822"])
@pytest.mark.parametrize("has_tree", [True, False])
@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        (b"=?utf-8?B?Y2Fmw6kucGRm?=", "caf\u00e9.pdf"),
        (b"=?utf-8?B?Y2Fmw6kt?=\r\n =?utf-8?B?bWVudS5wZGY=?=", "caf\u00e9-menu.pdf"),
        # Decodes once to text that is itself an encoded word.
        (b"=?utf-8?q?=3D=3Futf-8=3Fb=3FaGlkZGVu=3F=3D?=", "=_utf-8_b_aGlkZGVu_="),
        (b"plain.pdf", "plain.pdf"),
    ],
)
def test_encoded_words_in_a_quoted_filename_decode_once(monkeypatch, ctype, has_tree, filename, expected):
    import mailparser

    if not has_tree:
        monkeypatch.setattr(mailparser.MailParser, "mime_tree", "")
    part = f"Content-Type: {ctype}\r\n".encode() + b'Content-Disposition: attachment; filename="' + filename
    raw = _multipart(_COVER, part + b'"\r\n\r\nSubject: inner\r\n\r\nx')
    assert parse_eml_bytes(raw, source="names.eml").attachments == [expected]


def test_raw_eight_bit_filename_is_still_read():
    raw = _multipart(_COVER, _pdf_part("caf\u00e9.pdf".encode(), b"x"))
    assert parse_eml_bytes(raw, source="names.eml").attachments == ["caf\u00e9.pdf"]


def test_literal_and_real_names_that_decode_alike_stay_apart():
    literal = (
        f"Content-Type: application/pdf\r\nContent-Disposition: attachment; filename*=utf-8''"
        f"{quote(_LITERAL_WORD, safe='')}\r\n\r\nLITERAL"
    ).encode()
    parsed = parse_eml_bytes(_multipart(_COVER, literal, _pdf_part(b"hidden", b"REAL")), source="names.eml")
    assert [(p.filename, p.payload) for p in parsed.attachment_parts] == [
        ("=_utf-8_b_aGlkZGVu_=", b"LITERAL"), ("hidden", b"REAL"),
    ]


def test_attached_message_slug_uses_the_once_decoded_subject():
    def names(subject: bytes) -> list[str]:
        part = b"Content-Type: message/rfc822\r\n\r\nSubject: " + subject + b"\r\n\r\ninner"
        return parse_eml_bytes(_multipart(_COVER, part), source="slug.eml").attachments

    assert names(b"=?utf-8?q?Literal_=3D=3Futf-8=3Fb=3FaGlkZGVu=3F=3D?=") == ["literal-utf-8-b-aglkzgvu.eml"]
    assert names(b"=?utf-8?b?SGVsbG8=?=") == ["hello.eml"]


_HTML_FIRST = _html(b"<p>First version</p>")
_HTML_EMPTY = _html(b"<!-- empty -->")


@pytest.mark.parametrize(
    ("parts", "listed"),
    [
        # The converter shows one HTML branch, so each one must have something to show.
        ((_HTML_FIRST, _HTML_EMPTY, _CSV_TEXT), True),
        ((_CSV_TEXT, _HTML_EMPTY, _HTML_FIRST), True),
        ((_plain(b"PLAIN"), _HTML_EMPTY, _CSV_TEXT), True),
        ((_HTML_FIRST, _HTML_FIRST, _CSV_TEXT), False),
        ((_plain(b" "), _text_part("x-rendition", b"OTHER"), _HTML_FIRST), False),
        # AMP is never shown, so it is always kept.
        ((_plain(b" "), _text_part("x-amp-html", b"AMP"), _HTML_FIRST), True),
        ((_plain(b" "), _plain(b"PLAIN"), _CSV_TEXT), False),
        # Hidden text is removed from the body before it is shown.
        ((_html(b"<p hidden>x</p>"), _CSV_TEXT), True),
        ((_html(b"<div style='display:none'>x</div>"), _CSV_TEXT), True),
        ((_html(b"<p hidden>x</p><p>shown</p>"), _CSV_TEXT), False),
    ],
)
@pytest.mark.parametrize("strip", [True, False])
def test_rendition_needs_a_body_that_is_shown(tmp_path, parts, listed, strip):
    result, _, _, _ = _bundle(
        tmp_path, _multipart(*parts, subtype="alternative"), options=ConvertOptions(strip_hidden_text=strip)
    )
    assert len(result.attachments) == listed


@pytest.mark.parametrize("encoding", ["base64", "quoted-printable"])
@pytest.mark.parametrize("encoded_first", [True, False])
def test_text_shown_in_an_encoded_forward_does_not_hide_another_forwards_part(encoding, encoded_first):
    listed = b"Content-Type: message/rfc822\r\n\r\n" + _multipart(_COVER, _CSV_TEXT).replace(b"outside", b"inside")
    inner = _ROOT + _CSV_TEXT
    wire = (
        base64.encodebytes(inner) if encoding == "base64"
        else inner.replace(b"=", b"=3D").replace(b"CSVTEXT", b"CSV=54EXT")
    )
    shown = f"Content-Type: message/rfc822\r\nContent-Transfer-Encoding: {encoding}\r\n\r\n".encode() + wire
    parsed = parse_eml_bytes(
        _multipart(_COVER, *((shown, listed) if encoded_first else (listed, shown))), source="outer.eml"
    )
    assert b"CSVTEXT" in [part.payload for part in parsed.attachment_parts]


@pytest.mark.parametrize("ctype", ["message/rfc822", "application/pdf", "text/csv"])
@pytest.mark.parametrize("has_tree", [True, False])
@pytest.mark.parametrize("header", ["Content-Disposition: attachment; filename", "Content-Type: {}; name"])
@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("=?utf-8?b?SGk=?=.txt", "Hi.txt"),
        ("x=?utf-8?b?SGk=?=.txt", "xHi.txt"),
        ("x.=?utf-8?b?SGk=?=", "x.Hi"),
        ("x =?utf-8?b?SGk=?= y.txt", "x Hi y.txt"),
        ("caf\u00e9.txt", "caf\u00e9.txt"),
        ("\u00c5 \u0445\u043e =?utf-8?b?SGk=?=.txt", "\u00c5 \u0445\u043e Hi.txt"),
    ],
)
def test_a_declared_name_has_one_reading(monkeypatch, ctype, has_tree, header, filename, expected):
    import mailparser

    if not has_tree:
        monkeypatch.setattr(mailparser.MailParser, "mime_tree", "")
    declared = "" if header.startswith("Content-Type") else f"Content-Type: {ctype}\r\n"
    part = f'{declared}{header.format(ctype)}="{filename}"\r\n\r\nSubject: inner\r\n\r\nx'.encode()
    assert parse_eml_bytes(_multipart(_COVER, part), source="names.eml").attachments == [expected]


@pytest.mark.parametrize("ctype", ["message/rfc822", "application/pdf"])
@pytest.mark.parametrize(
    ("parameter", "expected"),
    [
        ("filename*=utf-8''\u0445\u043e%C3%A9.txt", "\u0445\u043e\u00e9.txt"),
        ("filename*=''\u0445\u043e.txt", "\u0445\u043e.txt"),
        ("filename*=no-charset''\u0445\u043e.txt", "\u0445\u043e.txt"),
        ("filename=\"=?utf-8?b?SGk=?=\r\n =?utf-8?b?SGk=?=\r\n there.txt\"", "HiHi there.txt"),
        ("filename*0=\"=?utf-8?b?\"; filename*1=\"SGk=?=\"", "Hi"),
    ],
)
def test_raw_and_folded_declared_names_are_read_once(ctype, parameter, expected):
    part = f"Content-Type: {ctype}\r\nContent-Disposition: attachment; {parameter}\r\n\r\nSubject: i\r\n\r\nx".encode()
    assert parse_eml_bytes(_multipart(_COVER, part), source="names.eml").attachments == [expected]


def test_attached_message_slug_decodes_a_word_that_touches_text():
    part = b"Content-Type: message/rfc822\r\n\r\nSubject: x=?utf-8?b?SGk=?=\r\n\r\ninner"
    assert parse_eml_bytes(_multipart(_COVER, part), source="slug.eml").attachments == ["xhi.eml"]


_CALENDAR = b"Content-Type: text/calendar\r\n\r\n" + _ICS
_INLINE = b"Content-Disposition: inline\r\n"


def _files(result) -> list[tuple[str, bytes]]:
    return [(path.name, path.read_bytes()) for path in result.attachments]


@pytest.mark.parametrize("text", [_plain(b"COVER"), _html(b"<p>COVER</p>")])
@pytest.mark.parametrize(("disposition", "prefix"), [(b"", "attachment"), (_INLINE, "inline")])
def test_unnamed_parts_after_the_closing_boundary_are_kept_before_source_deletion(tmp_path, text, disposition, prefix):
    payloads = {
        "application/pdf": _PDF_BYTES, "text/csv": _CSV, "text/calendar": _ICS, "image/png": _PNG,
        "application/octet-stream": b"\x00\xff", "application/json": b"{}", "text/markdown": b"MDTEXT",
        "text/tab-separated-values": b"a\tb",
    }
    raw = _late(text, late=[_bare_part(kind, data, disposition) for kind, data in payloads.items()])
    result, diag, front, body = _bundle(tmp_path, raw, handling="delete")
    suffixes = [".pdf", ".csv", ".ics", ".png", ".bin", ".json", ".md", ".bin"]
    names = [f"{prefix}-{number}{suffix}" for number, suffix in enumerate(suffixes, 1)]
    assert body == "COVER"
    assert _files(result) == list(zip(names, payloads.values(), strict=True))
    assert front["attachments"] == names
    assert front["calendar"] == ["Planning"]
    assert diag["attachments"] == {"referenced": 8, "retained": 8}
    assert "attachment_discarded_with_source_deleted" not in {warning["code"] for warning in diag["warnings"]}
    assert not result.source.exists()


@pytest.mark.parametrize(
    ("late", "shown", "files"),
    [
        (_CSV_TEXT, "MDTEXT\n\nCSVTEXT", []),
        (_bare_part("application/pdf", _PDF_BYTES), "MDTEXT", [("attachment-1.pdf", _PDF_BYTES)]),
        (_bare_part("application/pdf", _PDF_BYTES, _INLINE), "MDTEXT", [("inline-1.pdf", _PDF_BYTES)]),
        (_bare_part("image/png", _PNG), "MDTEXT", [("attachment-1.png", _PNG)]),
        (_bare_part("application/json", b"{}"), "MDTEXT\n\n{}", [("attachment-1.json", b"{}")]),
        (
            _bare_part("application/xml", b"<a>caf\xc3\xa9</a>"), "MDTEXT\n\n&lt;a&gt;café&lt;/a&gt;",
            [("attachment-1.xml", b"<a>caf\xc3\xa9</a>")],
        ),
        # A calendar part keeps other text out of the body, which is then listed.
        (_CALENDAR, "", [("attachment-1.md", b"MDTEXT"), ("attachment-2.ics", _ICS)]),
        (
            _CALENDAR.replace(b"calendar", b"calendar; name=a.ics"), "",
            [("a.ics", _ICS), ("attachment-2.md", b"MDTEXT")],
        ),
    ],
)
def test_part_after_the_closing_boundary_without_a_plain_or_html_body(tmp_path, late, shown, files):
    result, diag, front, body = _bundle(tmp_path, _late(_MD, late=[late]))
    assert body == shown
    assert _files(result) == files
    assert front.get("calendar") == (["Planning"] if b"text/calendar" in late else None)
    counts = {"referenced": len(files), "retained": len(files)} if files else None
    assert diag.get("attachments") == counts


@pytest.mark.parametrize("subtype", ["csv", "markdown"])
@pytest.mark.parametrize(
    ("shown", "listed"),
    [
        (_html(b"<p>COVER</p>"), False),
        (_plain(b"COVER"), False),
        (_html(b"<p hidden>x</p>"), True),
        (_plain(b" "), True),
    ],
)
def test_late_rendition_of_a_shown_body_stays_unlisted(tmp_path, subtype, shown, listed):
    text = _text_part(subtype, b"RENDITION")
    shapes = {
        "text late": _late(shown, late=[text], subtype="alternative"),
        "body late": _late(text, late=[shown], subtype="alternative"),
        "both late": _late(_bare_part("image/png", _PNG), late=[text, shown], subtype="alternative"),
        "nested": _late(_COVER, late=[_alternative(text, shown)]),
    }
    for name, raw in shapes.items():
        (tmp_path / name).mkdir()
        result, _, _, _ = _bundle(tmp_path / name, raw)
        texts = [path.read_bytes() for path in result.attachments if path.suffix != ".png"]
        assert texts == ([b"RENDITION"] if listed else []), name
    # Beside a body, and not a rendition of it.
    result, _, _, _ = _bundle(tmp_path, _late(shown, late=[text]))
    assert [path.read_bytes() for path in result.attachments] == [b"RENDITION"]


_LISTED_BY_MAIL_PARSER = {
    "name": _NAMED_PDF,
    "attachment disposition": _bare_part("application/pdf", b"PDF", b"Content-Disposition: attachment\r\n"),
    "Content-ID": _bare_part("image/png", _PNG, b"Content-ID: <plot@example.org>\r\n"),
    "calendar name": _CALENDAR.replace(b"calendar", b"calendar; name=a.ics"),
    "calendar Content-ID": _CALENDAR.replace(b"\r\n", b"\r\nContent-ID: <c@example.org>\r\n", 1),
    "rtf": _bare_part("text/rtf", b"{rtf}"),
    "application/rtf": _bare_part("application/rtf", b"{rtf}"),
    "forward": b"Content-Type: message/rfc822\r\n\r\nSubject: fw\r\n\r\nInner",
    "report": b"Content-Type: message/delivery-status\r\n\r\nReporting-MTA: dns; x\r\n",
    "headers": b"Content-Type: text/rfc822-headers\r\n\r\nSubject: x\r\n",
    "fragment": b"Content-Type: message/partial; id=x; number=1\r\n\r\nSubject: F\r\n\r\nFRAGMENT",
}


@pytest.mark.parametrize("payloads", [True, False])
@pytest.mark.parametrize("cover", [_COVER, _CSV_TEXT])
@pytest.mark.parametrize("late", _LISTED_BY_MAIL_PARSER.values(), ids=_LISTED_BY_MAIL_PARSER)
def test_late_part_that_is_already_listed_is_kept_once(late, cover, payloads):
    # An unnamed PDF beside it takes the path that merges the two inventories.
    for extra in ([], [_bare_part("application/pdf", _PDF_BYTES)]):
        parsed = parse_eml_bytes(
            _late(cover, late=[late, *extra]), source="late.eml", include_attachment_payloads=payloads,
        )
        listed = [name for name in parsed.attachments if not name.endswith(".csv")]
        assert len(listed) == 1 + len(extra)


def test_equal_parts_on_both_sides_of_the_closing_boundary_are_all_kept(tmp_path):
    pdf = _bare_part("application/pdf", _PDF_BYTES)
    equal = [pdf, _CSV_TEXT, _CALENDAR, _bare_part("text/rtf", b"{rtf}")]
    result, diag, front, _ = _bundle(tmp_path, _late(_COVER, *equal, late=equal))
    assert Counter(path.suffix for path in result.attachments) == {".pdf": 2, ".csv": 2, ".ics": 2, ".rtf": 2}
    assert front["calendar"] == ["Planning"] * 2
    assert diag["attachments"] == {"referenced": 8, "retained": 8}


@pytest.mark.parametrize("payloads", [True, False])
def test_late_part_beside_an_equal_one_that_mail_parser_lists_is_kept(payloads):
    listed = _bare_part("application/pdf", _PDF_BYTES, b"Content-Disposition: attachment\r\n")
    bare = _bare_part("application/pdf", _PDF_BYTES)
    for raw in (_late(_COVER, late=[listed, bare]), _late(_COVER, bare, late=[listed]), _late(_COVER, listed, late=[bare])):
        parsed = parse_eml_bytes(raw, source="late.eml", include_attachment_payloads=payloads)
        assert parsed.attachments == ["attachment-1.pdf", "attachment-2.pdf"]


@pytest.mark.parametrize("subtype", ["plain", "html"])
def test_late_text_file_leaves_other_text_as_the_body(tmp_path, subtype):
    file = f"Content-Type: text/{subtype}\r\nContent-Disposition: attachment; filename=note\r\n\r\nFILE".encode()
    result, _, _, body = _bundle(tmp_path, _late(_MD, late=[file, _CSV_TEXT]))
    assert body == "MDTEXT\n\nCSVTEXT"
    assert _files(result) == [("note", b"FILE")]


def test_late_content_id_part_resolves_as_sent(tmp_path):
    cid = "e\u0301@example.org"
    image = _bare_part("image/png", _PNG, f"Content-ID: <{cid}>\r\n".encode())
    raw = _late(_html(f'<img alt="Chart" src="cid:{cid}">'.encode()), late=[image, _bare_part("image/png", _PNG)])
    parsed = parse_eml_bytes(raw, source="late.eml")
    assert parsed.inline_cid_to_filename == {cid: "inline-1.png"}
    assert list(parsed.inline_cid_to_data_uri) == [cid]
    assert parsed.attachments == ["inline-1.png", "attachment-2.png"]


@pytest.mark.parametrize("enabled", [True, False])
def test_late_calendar_summary_is_optional(tmp_path, enabled):
    result, _, front, body = _bundle(
        tmp_path, _late(_COVER, late=[_CALENDAR]), options=ConvertOptions(no_calendar_summary=not enabled),
    )
    assert body == "Cover note."
    assert front.get("calendar") == (["Planning"] if enabled else None)
    assert _files(result) == [("attachment-1.ics", _ICS)]


def test_late_parts_are_listed_without_being_decoded(monkeypatch):
    raw = _late(
        _COVER, late=[_bare_part("application/pdf", _PDF_BYTES), _CSV_TEXT, _bare_part("application/ics", _ICS)],
    )
    calls = _count_part_decodes(monkeypatch)
    parsed = _parse_names_only(raw)
    assert parsed.attachments == ["attachment-1.pdf", "attachment-2.csv", "attachment-3.ics"]
    assert (parsed.attachment_parts, parsed.calendar_parts) == ([], [])
    assert calls == {}


@pytest.mark.parametrize("handling", ["delete", "copy"])
def test_undecodable_late_part_is_reported(tmp_path, handling):
    broken = b"Content-Type: application/pdf\r\nContent-Transfer-Encoding: base64\r\n\r\nQ"
    result, diag, front, body = _bundle(tmp_path, _late(_COVER, late=[broken]), handling=handling)
    assert body == "Cover note."
    assert (result.attachments, front["attachments"]) == ([], [])
    assert diag["attachments"] == {"referenced": 1, "retained": 0}
    messages = [warning["message"] for warning in diag["warnings"]]
    assert any("'attachment-1.pdf' has no decodable payload" in message for message in messages)
    codes = {warning["code"] for warning in diag["warnings"]}
    assert ("attachment_discarded_with_source_deleted" in codes) == (handling == "delete")


@pytest.mark.parametrize("semicolons", [1, 51])
def test_unnamed_parts_of_a_late_nested_multipart_are_kept(tmp_path, semicolons):
    """With 51 the boundary does not fit the header limits and is restored."""
    inner = (
        b"Content-Type: multipart/mixed" + b";" * semicolons + b" boundary=in\r\n\r\n"
        + b"".join(b"--in\r\n" + part + b"\r\n" for part in (_bare_part("application/pdf", _PDF_BYTES), _CSV_TEXT, _CALENDAR))
        + b"--in--"
    )
    outer = b"Content-Type: multipart/mixed; boundary=mid\r\n\r\n--mid\r\n" + inner + b"\r\n--mid\r\n" + _MD + b"\r\n--mid--"
    result, _, front, body = _bundle(tmp_path, _late(_COVER, late=[outer]))
    assert body == "Cover note."
    assert _files(result) == [
        ("attachment-1.pdf", _PDF_BYTES), ("attachment-2.csv", b"CSVTEXT"), ("attachment-3.ics", _ICS),
        ("attachment-4.md", b"MDTEXT"),
    ]
    assert front["calendar"] == ["Planning"]


def _boundary_clash(before: bytes, *parts: bytes) -> bytes:
    """``parts`` in a multipart whose first delimiter closes the one around it."""
    return (
        _ROOT + b"Content-Type: multipart/mixed; boundary=b\r\n\r\n--b\r\n" + before
        + b'\r\n--b\r\nContent-Type: multipart/mixed; boundary="b--"\r\n\r\n'
        + b"".join(b"--b--\r\n" + part + b"\r\n" for part in parts) + b"--b----\r\n--b--\r\n"
    )


def test_unnamed_parts_behind_a_boundary_clash_are_kept(tmp_path):
    parts = _bare_part("application/pdf", _PDF_BYTES), _CSV_TEXT, _CALENDAR, _NAMED_PDF
    result, _, front, body = _bundle(tmp_path, _boundary_clash(_COVER, *parts), handling="delete")
    assert body == "Cover note."
    assert _files(result) == [
        ("a.pdf", b"PDF"), ("attachment-2.pdf", _PDF_BYTES), ("attachment-3.csv", b"CSVTEXT"), ("attachment-4.ics", _ICS),
    ]
    assert front["calendar"] == ["Planning"]


def test_text_behind_a_boundary_clash_is_still_shown(tmp_path):
    png = _bare_part("image/png", _PNG)
    result, _, _, body = _bundle(tmp_path, _boundary_clash(png, _plain(b"INNER"), _CALENDAR))
    assert body == "INNER"
    assert [path.suffix for path in result.attachments] == [".png", ".ics"]
    # The same with other text, which ends in one place.
    pdf = _bare_part("application/pdf", _PDF_BYTES)
    result, _, _, body = _bundle(tmp_path, _boundary_clash(png, _CSV_TEXT, pdf))
    assert body == "CSVTEXT"
    assert [path.suffix for path in result.attachments] == [".png", ".pdf"]


@pytest.mark.parametrize("late_text", [True, False])
def test_text_shown_in_a_late_forward_does_not_hide_another_forwards_part(late_text):
    forward = b"Content-Type: message/rfc822\r\n\r\n"
    listed = forward + _multipart(_COVER, _CSV_TEXT).replace(b"outside", b"inside")
    if late_text:
        raw = _late(_COVER, listed, late=[forward + _ROOT + _CSV_TEXT])
    else:
        # The text is after the closing boundary of a forward.
        shown = _late(_MD, late=[_CSV_TEXT]).replace(b"outside", b"inside")
        raw = _multipart(_COVER, listed, forward + shown)
    parsed = parse_eml_bytes(raw, source="outer.eml")
    assert "CSVTEXT" in parsed.embedded_messages[1].text_body
    assert [part.payload for part in parsed.attachment_parts].count(b"CSVTEXT") == 1


def test_unnamed_parts_of_a_late_forward_are_kept_in_its_file(tmp_path):
    inner = _multipart(_COVER, _bare_part("application/pdf", _PDF_BYTES), _CSV_TEXT).replace(b"outside", b"inside")
    result, _, _, body = _bundle(tmp_path, _late(_plain(b"OUTER"), late=[b"Content-Type: message/rfc822\r\n\r\n" + inner]))
    assert "Cover note." in body and "CSVTEXT" not in body
    assert [path.name for path in result.attachments] == ["cover.eml"]
    assert result.attachments[0].read_bytes() == inner.removesuffix(b"\r\n") + b"\r\n"


_PDF = _bare_part("application/pdf", _PDF_BYTES)
_FORWARD = b"Content-Type: message/rfc822\r\n\r\nSubject: F\r\n\r\nFORWARDED"
_REPORT = b"Content-Type: message/delivery-status\r\n\r\nReporting-MTA: dns; x\r\n\r\nAction: failed\r\n"
_NOTE = b"Content-Type: text/plain; name=note.txt\r\n"
_LONG_BOUNDARY = b"x" * 2001
_ONLY_MAIL_PARSER_SPLITS = {
    "latin-1": (b'"C\xe9"', b"C\xe9"),
    "utf-8": ('"Cé"'.encode(), "Cé".encode()),
    "over the header limit": (_LONG_BOUNDARY, _LONG_BOUNDARY),
}


def _payloads(result) -> list[bytes]:
    return [path.read_bytes() for path in result.attachments]


@pytest.mark.parametrize("wrap", [lambda part: _late(_COVER, late=[part]), lambda part: _boundary_clash(_COVER, part)])
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("boundary", _ONLY_MAIL_PARSER_SPLITS.values(), ids=_ONLY_MAIL_PARSER_SPLITS)
def test_recovered_parts_of_a_multipart_only_mail_parser_splits_are_kept(tmp_path, wrap, nested, boundary):
    inner = _divergent_multipart(*boundary, _PDF, _CSV_TEXT, _CALENDAR, _NAMED_PDF, _FORWARD)
    if nested:
        inner = _divergent_multipart(b"mid", b"mid", inner, _MD)
    result, diag, front, body = _bundle(tmp_path, wrap(inner), handling="delete")
    expected = [_PDF_BYTES, b"CSVTEXT", _ICS, b"PDF", b"Subject: F\r\n\r\nFORWARDED"] + [b"MDTEXT"] * nested
    assert Counter(_payloads(result)) == Counter(expected)
    assert front["calendar"] == ["Planning"]
    assert body.startswith("Cover note.") and "FORWARDED" in body
    assert "CSVTEXT" not in body
    assert diag["attachments"] == {"referenced": len(expected), "retained": len(expected)}


def test_rendition_in_a_late_multipart_only_mail_parser_splits_stays_unlisted(tmp_path):
    late = _divergent_multipart(b'"C\xe9"', b"C\xe9", _plain(b"SHOWN"), _CSV_TEXT, _PDF)
    late = late.replace(b"multipart/mixed", b"multipart/alternative")
    result, _, _, body = _bundle(tmp_path, _late(_COVER, late=[late]))
    assert "SHOWN" in body
    assert _payloads(result) == [_PDF_BYTES]


@pytest.mark.parametrize("payloads", [True, False])
def test_parts_of_a_forward_in_a_multipart_only_mail_parser_splits_are_not_listed(payloads):
    forward = b"Content-Type: message/rfc822\r\n\r\n" + _multipart(_COVER, _PDF, _CSV_TEXT).replace(b"outside", b"inside")
    raw = _late(_COVER, late=[_divergent_multipart(b'"C\xe9"', b"C\xe9", forward, _MD)])
    parsed = parse_eml_bytes(raw, source="late.eml", include_attachment_payloads=payloads)
    assert parsed.attachments == ["cover.eml", "attachment-2.md"]


@pytest.mark.parametrize("branch", [(b"C D", b"C D"), (b"C D", b"C"), (b'"C\xe9"', b"C\xe9")])
def test_parsers_that_disagree_elsewhere_do_not_lose_parts_behind_a_boundary_clash(tmp_path, branch):
    before = _divergent_multipart(*branch, _COVER)
    result, _, _, body = _bundle(tmp_path, _boundary_clash(before, _PDF, _CSV_TEXT))
    if branch == (b"C D", b"C"):
        # As without the clash, mail-parser finds no plain text, so other text is the body.
        assert body.endswith("CSVTEXT")
        assert _payloads(result) == [_PDF_BYTES]
    else:
        assert body == "Cover note."
        assert _payloads(result) == [_PDF_BYTES, b"CSVTEXT"]


_READINGS = {
    "clash": lambda part: _boundary_clash(_COVER, part),
    "late": lambda part: _late(_COVER, late=[part]),
}


@pytest.mark.parametrize("payloads", [True, False])
@pytest.mark.parametrize("wrap", _READINGS.values(), ids=_READINGS)
@pytest.mark.parametrize(
    ("first", "second"),
    [
        (_CSV_TEXT, _NAMED_PDF),
        # Alike but for their bytes, or their name.
        (_bare_part("application/pdf", b"ONE"), _bare_part("application/pdf", b"TWO")),
        (_pdf_part(b"a.pdf", b"ONE"), _pdf_part(b"a.pdf", b"TWO")),
        (_pdf_part(b"a.pdf", b"ONE"), _pdf_part(b"b.pdf", b"ONE")),
        (_bare_part("text/rtf", b"ONE"), _bare_part("text/rtf", b"TWO")),
    ],
    ids=["type", "bytes", "bytes of a name", "name", "rtf"],
)
def test_different_parts_in_two_readings_of_a_recovered_multipart_are_both_kept(wrap, payloads, first, second):
    """Each parser takes one of the two delimiters for the declared boundary."""
    inner = _divergent_multipart(b"C D", b"C", first) + b"\r\n--C D\r\n" + second + b"\r\n--C D--"
    parsed = parse_eml_bytes(wrap(inner), source="two.eml", include_attachment_payloads=payloads)
    assert len(parsed.attachments) == 2
    if payloads:
        expected = [part.partition(b"\r\n\r\n")[2] for part in (first, second)]
        expected = [base64.b64decode(data) if b"base64" in part else data for part, data in zip((first, second), expected)]
        assert sorted(part.payload for part in parsed.attachment_parts) == sorted(expected)


@pytest.mark.parametrize("payloads", [True, False])
@pytest.mark.parametrize("wrap", _READINGS.values(), ids=_READINGS)
@pytest.mark.parametrize("retained", [True, False])
@pytest.mark.parametrize("kind", ["text/rtf", "application/rtf", "application/pdf", "text/csv", "text/calendar"])
def test_part_both_parsers_find_at_different_places_is_kept_once(monkeypatch, wrap, payloads, retained, kind):
    if not retained:
        monkeypatch.setattr("dead_letter.core.mime._retained_parts", lambda parsed: {})
    part = _divergent_multipart(b'"C D"', b"C D", _bare_part(kind, b"ONLY"))
    parsed = parse_eml_bytes(
        wrap(_divergent_multipart(b"C D", b"C", part)), source="once.eml", include_attachment_payloads=payloads,
    )
    assert len(parsed.attachments) == 1


@pytest.mark.parametrize("payloads", [True, False])
@pytest.mark.parametrize("wrap", _READINGS.values(), ids=_READINGS)
@pytest.mark.parametrize("retained", [True, False])
@pytest.mark.parametrize(
    "part",
    [
        _NAMED_PDF, _PDF, _bare_part("application/pdf", b"PDF", b"Content-Disposition: attachment\r\n"),
        _bare_part("image/png", _PNG, b"Content-ID: <plot@example.org>\r\n"),
    ],
    ids=["name", "unnamed", "attachment disposition", "Content-ID"],
)
def test_part_only_one_parser_finds_in_a_recovered_multipart_is_kept(monkeypatch, wrap, payloads, retained, part):
    if not retained:
        monkeypatch.setattr("dead_letter.core.mime._retained_parts", lambda parsed: {})
    parsed = parse_eml_bytes(
        wrap(_divergent_multipart(b"C D", b"C", part)), source="one.eml", include_attachment_payloads=payloads,
    )
    assert len(parsed.attachments) == 1
    if part is _NAMED_PDF:
        assert parsed.attachments == ["a.pdf"]


def test_forward_behind_a_boundary_clash_is_kept_and_shown(tmp_path):
    result, _, _, body = _bundle(tmp_path, _boundary_clash(_COVER, _FORWARD, _PDF), handling="delete")
    assert _files(result) == [("f.eml", b"Subject: F\r\n\r\nFORWARDED"), ("attachment-2.pdf", _PDF_BYTES)]
    assert body.startswith("Cover note.")
    assert "## Attached message" in body and "FORWARDED" in body


def test_report_behind_a_boundary_clash_is_kept_and_summarized(tmp_path):
    raw = _boundary_clash(_COVER, _REPORT, _PDF)
    result, _, _, body = _bundle(tmp_path, raw)
    assert _payloads(result) == [_REPORT.partition(b"\r\n\r\n")[2].removesuffix(b"\r\n") + b"\r\n", _PDF_BYTES]
    assert body.startswith("Cover note.")
    assert [part.content_type for part in parse_eml_bytes(raw, source="r.eml").report_parts] == ["message/delivery-status"]


@pytest.mark.parametrize("recover", [
    lambda first, *rest: _boundary_clash(first, *rest), lambda first, *rest: _late(first, late=list(rest)),
])
def test_text_recovered_beside_a_calendar_part_is_shown(tmp_path, recover):
    result, _, front, body = _bundle(tmp_path, recover(_CALENDAR, _plain(b"INNER"), _PDF))
    assert body == "INNER"
    assert Counter(_payloads(result)) == Counter([_ICS, _PDF_BYTES])
    assert front["calendar"] == ["Planning"]


@pytest.mark.parametrize("recover", [
    lambda first, *rest: _boundary_clash(first, *rest), lambda first, *rest: _late(first, late=list(rest)),
    lambda *parts: _multipart(*parts),
])
@pytest.mark.parametrize(("disposition", "shown"), [(_INLINE, ""), (b"", "MDTEXT\n\nCSVTEXT")])
def test_named_text_file_hides_other_text_only_when_inline(tmp_path, recover, disposition, shown):
    file = _NOTE + disposition + b"\r\nFILE"
    result, _, _, body = _bundle(tmp_path, recover(_MD, file, _CSV_TEXT))
    assert body == shown
    assert Counter(_payloads(result)) == Counter([b"FILE"] if shown else [b"FILE", b"MDTEXT", b"CSVTEXT"])


@pytest.mark.parametrize("calendar", [[], [_CALENDAR]])
def test_text_behind_a_boundary_clash_is_one_rendition_of_its_alternative(tmp_path, calendar):
    clash = _boundary_clash(_plain(b"PLAIN"), _html(b"<p>HTML</p>"), _PDF).removeprefix(_ROOT)
    clash = clash.replace(b"mixed", b"alternative", 1)
    result, _, _, body = _bundle(tmp_path, _multipart(_plain(b"BEFORE"), clash, _plain(b"AFTER"), *calendar))
    assert body.split() == ["BEFORE", "HTML", "AFTER"]
    assert Counter(_payloads(result)) == Counter([_PDF_BYTES] + [_ICS] * len(calendar))


@pytest.mark.parametrize("payloads", [True, False])
def test_parts_the_stdlib_tree_holds_are_not_listed_again_from_a_boundary_clash(payloads):
    """The stdlib parser takes ``C`` for the outer boundary and mail-parser ``C D``, so only that one sees a clash."""
    middle = b"Content-Type: multipart/mixed; boundary=mid\r\n\r\n"
    raw = (
        _ROOT + b"Content-Type: multipart/mixed; boundary=C D\r\n\r\n--C\r\n" + middle + b"--C D\r\n" + middle
        + b'--mid\r\nContent-Type: multipart/mixed; boundary="C D--"\r\n\r\n--C D--\r\n' + _PDF
        + b"\r\n--C D--\r\n" + _FORWARD + b"\r\n--C D----\r\n--mid--\r\n--C--\r\n"
    )
    parsed = parse_eml_bytes(raw, source="held.eml", include_attachment_payloads=payloads)
    assert sorted(name.rpartition(".")[2] for name in parsed.attachments) == ["eml", "pdf"]
    assert len(parsed.embedded_messages) == 1


def test_text_of_a_digest_behind_a_boundary_clash_is_not_shown(tmp_path):
    raw = _boundary_clash(_CALENDAR, _plain(b"INNER"), _PDF).replace(b'mixed; boundary="b--"', b'digest; boundary="b--"')
    _, _, _, body = _bundle(tmp_path, raw)
    assert body == ""


@pytest.mark.parametrize("tree", [None, "", [], [None] * 9, "truncated"])
def test_late_parts_are_kept_when_the_replaced_tree_does_not_describe_them(monkeypatch, tree):
    """The slots come from mail-parser's own tree; the other one gives body roles only."""
    from dead_letter.core import mime

    known = mime._without_known_late_parts
    seen = []

    def replaced(candidates, parsed, texts, **options):
        entries = parsed.mime_tree[:2] if tree == "truncated" else tree
        seen.append(known(candidates, parsed, mime._BodyTexts([], [], [], entries), **options))
        return known(candidates, parsed, texts, **options)

    monkeypatch.setattr(mime, "_without_known_late_parts", replaced)
    parse_eml_bytes(_late(_MD, late=[_NAMED_PDF, _PDF, _CSV_TEXT]), source="late.eml")
    assert [c.part.get_content_type() for c in seen[0] if c.late] == ["application/pdf", "text/csv"]


@pytest.mark.parametrize("tree", ["", [], [None] * 9])
def test_late_parts_are_kept_without_a_usable_attachment_tree(tree):
    from types import SimpleNamespace

    from dead_letter.core import mime

    part = mime._text_part("csv", "x")
    late = mime._StdlibAttachmentCandidate(3, part, "", "", "", late=True)
    parsed = SimpleNamespace(mime_tree=tree)
    assert mime._without_known_late_parts([late], parsed, mime._BodyTexts([], [], [], tree), other_text_shown=True) == [late]


@pytest.mark.parametrize("payloads", [True, False])
@pytest.mark.parametrize("part", [_NAMED_PDF, _PDF, _CSV_TEXT], ids=["named-pdf", "unnamed-pdf", "unnamed-csv"])
@pytest.mark.parametrize("mode", ["late", "clash"])
def test_equal_independent_siblings_beside_a_divergent_recovered_multipart_both_survive(mode, part, payloads):
    divergent = _divergent_multipart(b"C D", b"C", part)
    raw = _late(_COVER, late=[divergent, part]) if mode == "late" else _boundary_clash(_COVER, divergent, part)
    parsed = parse_eml_bytes(raw, source="sib.eml", include_attachment_payloads=payloads)
    assert len(parsed.attachments) == 2
    if part is _NAMED_PDF:
        assert parsed.attachments == ["a.pdf", "a.pdf"]


@pytest.mark.parametrize("payloads", [True, False])
@pytest.mark.parametrize("wrap", _READINGS.values(), ids=_READINGS)
@pytest.mark.parametrize("ctype", ["application/pdf", "text/rtf"])
def test_padded_and_unpadded_base64_of_same_bytes_in_divergent_readings_keep_one_attachment(wrap, ctype, payloads):
    padded = f"Content-Type: {ctype}\r\nContent-Transfer-Encoding: base64\r\n\r\nQUI=".encode()
    unpadded = f"Content-Type: {ctype}\r\nContent-Transfer-Encoding: base64\r\n\r\nQUI".encode()
    inner = _divergent_multipart(b"C D", b"C", padded) + b"\r\n--C D\r\n" + unpadded + b"\r\n--C D--"
    parsed = parse_eml_bytes(wrap(inner), source="b64.eml", include_attachment_payloads=payloads)
    assert len(parsed.attachments) == 1
    if payloads:
        assert [part.payload for part in parsed.attachment_parts] == [b"AB"]


@pytest.mark.parametrize("other_wire", [b"Q", b"QUI=junk"], ids=["undecodable", "trailing-garbage"])
def test_undecodable_or_defective_base64_stays_distinct_in_divergent_readings(tmp_path, other_wire):
    valid = b"Content-Type: application/pdf\r\nContent-Transfer-Encoding: base64\r\n\r\nQUI="
    other = b"Content-Type: application/pdf\r\nContent-Transfer-Encoding: base64\r\n\r\n" + other_wire
    inner = _divergent_multipart(b"C D", b"C", valid) + b"\r\n--C D\r\n" + other + b"\r\n--C D--"
    result, diag, _, _ = _bundle(tmp_path, _late(_COVER, late=[inner]))
    assert diag["attachments"]["referenced"] == 2
    assert any(warning["code"] == "mime_defect" for warning in diag["warnings"])
    assert b"AB" in _payloads(result)


@pytest.mark.parametrize("wrap", _READINGS.values(), ids=_READINGS)
@pytest.mark.parametrize("base", [_FORWARD, _REPORT], ids=["forward", "report"])
def test_isolated_parts_in_divergent_readings_reconcile_by_content_id(wrap, base):
    cid_one = b"Content-ID: <one>\r\n" + base
    cid_two = b"Content-ID: <two>\r\n" + base
    cid_one_extra = b"X-Note: extra\r\nContent-ID: <one>\r\n" + base
    distinct = _divergent_multipart(b"C D", b"C", cid_one) + b"\r\n--C D\r\n" + cid_two + b"\r\n--C D--"
    equal = _divergent_multipart(b"C D", b"C", cid_one) + b"\r\n--C D\r\n" + cid_one + b"\r\n--C D--"
    equal_extra = _divergent_multipart(b"C D", b"C", cid_one) + b"\r\n--C D\r\n" + cid_one_extra + b"\r\n--C D--"
    assert len(parse_eml_bytes(wrap(distinct), source="iso.eml").attachments) == 2
    assert len(parse_eml_bytes(wrap(equal), source="iso.eml").attachments) == 1
    assert len(parse_eml_bytes(wrap(equal_extra), source="iso.eml").attachments) == 1


@pytest.mark.parametrize("retained", [True, False])
@pytest.mark.parametrize("boundary", [(b"dig", b"dig"), _ONLY_MAIL_PARSER_SPLITS["latin-1"]], ids=["ascii", "latin-1"])
@pytest.mark.parametrize("mode", ["clash", "late"])
def test_reconstructed_digest_inside_divergent_boundary_never_leaks_into_outer_body(monkeypatch, mode, boundary, retained):
    if not retained:
        monkeypatch.setattr("dead_letter.core.mime._retained_parts", lambda parsed: {})
    digest = _divergent_multipart(*boundary, _plain(b"HIDDEN"), _PDF).replace(b"multipart/mixed", b"multipart/digest", 1)
    raw = _boundary_clash(_CALENDAR, digest) if mode == "clash" else _late(_CALENDAR, late=[digest])
    parsed = parse_eml_bytes(raw, source="dig.eml")
    assert parsed.text_body == ""
    assert len(parsed.attachments) == (2 if retained or boundary == (b"dig", b"dig") else 1)

    outer_boundary = (b"mix", b"mix") if boundary == (b"dig", b"dig") else (b'"M\xe9"', b"M\xe9")
    mixed = _divergent_multipart(*outer_boundary, _plain(b"VISIBLE"), digest)
    mixed_raw = _boundary_clash(_CALENDAR, mixed) if mode == "clash" else _late(_CALENDAR, late=[mixed])
    assert parse_eml_bytes(mixed_raw, source="mix.eml").text_body == "VISIBLE"


def test_names_only_unmatched_quoted_printable_part_does_not_decode_unrelated_files(monkeypatch):
    qp_pdf = b"Content-Type: application/pdf\r\nContent-Transfer-Encoding: quoted-printable\r\n\r\n=25PDF"
    qp_pdf2 = b"Content-Type: application/pdf\r\nContent-Transfer-Encoding: quoted-printable\r\n\r\n=25PDF2"
    qp_json = b"Content-Type: application/json\r\nContent-Transfer-Encoding: quoted-printable\r\n\r\n=7B=7D"

    # Without a same-entity header collision, nothing is decoded.
    calls = _count_part_decodes(monkeypatch)
    parsed = _parse_names_only(_late(_COVER, late=[_divergent_multipart(b"C D", b"C", qp_pdf), qp_json, _CALENDAR]))
    assert len(parsed.attachments) == 3
    assert calls == {}

    # With a same-entity PDF collision, only the colliding PDFs decode; unrelated JSON and calendar do not.
    calls.clear()
    colliding = _divergent_multipart(b"C D", b"C", qp_pdf) + b"\r\n--C D\r\n" + qp_pdf2 + b"\r\n--C D--"
    parsed_col = _parse_names_only(_late(_COVER, late=[colliding, qp_json, _CALENDAR]))
    assert len(parsed_col.attachments) == 4
    assert {kind for _, kind in calls} == {"application/pdf"}
