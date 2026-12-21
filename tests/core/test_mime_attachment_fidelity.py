"""MIME body isolation and attachment fidelity across parsing and bundle writing."""

from __future__ import annotations

import base64
import binascii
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
        b"Content-Transfer-Encoding: base64\r\n\r\nUE5H",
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
        assert result.attachments[1].read_bytes() == b"PNG"
        assert (
            "data:image/png;base64,UE5H" if embed else "cid:plot@example.org"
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


@pytest.mark.parametrize("kind", ["text/plain", "message/rfc822"])
def test_literal_encoded_word_in_attachment_name(tmp_path, kind):
    part = (
        f"Content-Type: {kind}\r\n".encode()
        + b"Content-Disposition: attachment; filename*=utf-8''%3D%3Futf-8%3Fb%3FaGlkZGVu%3F%3D.txt\r\n"
        + b"\r\nSubject: Note\r\n\r\nnotes"
    )
    result, _, front, _ = _bundle(tmp_path, _multipart(_COVER, part))
    assert [p.name for p in result.attachments] == ["=_utf-8_b_aGlkZGVu_=.txt"]
    assert front["attachments"] == ["=_utf-8_b_aGlkZGVu_=.txt"]


def test_literal_encoded_word_in_forwarded_subject(tmp_path):
    subject = base64.b64encode(b"Literal =?utf-8?b?aGlkZGVu?=")
    part = b"Content-Type: message/rfc822\r\n\r\nSubject: =?utf-8?b?" + subject + b"?=\r\n\r\nnotes"
    result, _, front, _ = _bundle(tmp_path, _multipart(_COVER, part))
    assert [p.name for p in result.attachments] == ["literal-utf-8-b-aglkzgvu.eml"]
    assert front["attachments"] == ["literal-utf-8-b-aglkzgvu.eml"]
