"""Unit and adversarial tests for large-base64 attachment pre-stubbing and mail-parser 4.19.0 fixes."""

from __future__ import annotations

import base64
import itertools
import random
import re
from email import policy
from email.message import EmailMessage
from pathlib import Path

import pytest

import dead_letter.core._mime_stub as stub_module
import dead_letter.core.mime as mime_module
from dead_letter.core._mime_stub import (
    LARGE_MESSAGE_THRESHOLD,
    _MIN_PART_BYTES,
    _find_stub_spans,
    _is_clean_ascii_headers,
    _is_strict_base64,
    _split_headers,
    stub_large_binary_attachments,
)
from dead_letter.core.mime import parse_eml_bytes

_ONE_MIB_PAYLOAD = bytes(range(256)) * 4096


def _build_multipart_raw(
    part_headers: str,
    part_body: bytes,
    *,
    boundary: str = "outer-boundary-123",
    newline: bytes = b"\r\n",
    extra_part: bytes = b"",
) -> bytes:
    b = boundary.encode("ascii")
    nl = newline
    head = (
        b"From: alice@example.com" + nl
        + b"To: bob@example.com" + nl
        + b"Subject: Stub test" + nl
        + b"Date: Mon, 28 Sep 2026 12:00:00 +0000" + nl
        + b"MIME-Version: 1.0" + nl
        + b'Content-Type: multipart/mixed; boundary="' + b + b'"' + nl
        + nl
        + b"--" + b + nl
        + b"Content-Type: text/plain; charset=utf-8" + nl
        + nl
        + b"Plain body text." + nl
        + b"--" + b + nl
        + b"Content-Type: text/html; charset=utf-8" + nl
        + nl
        + b"<p>HTML body text.</p>" + nl
        + extra_part
        + b"--" + b + nl
        + part_headers.replace("\n", newline.decode("ascii")).encode("ascii")
        + nl + nl
        + part_body + nl
        + b"--" + b + b"--" + nl
    )
    return head


def _encoded_lines(data: bytes, *, newline: bytes = b"\r\n") -> bytes:
    b64 = base64.b64encode(data)
    return newline.join(b64[i : i + 76] for i in range(0, len(b64), 76))


@pytest.mark.parametrize("newline", [b"\r\n", b"\n"], ids=["crlf", "lf"])
def test_1mib_binary_attachment_matches_unstubbed_parsed_email(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, newline: bytes
) -> None:
    part_headers = (
        "Content-Type: application/octet-stream; name=\"blob.bin\"\n"
        "Content-Transfer-Encoding: base64\n"
        "Content-Disposition: attachment; filename=\"blob.bin\""
    )
    raw = _build_multipart_raw(
        part_headers, _encoded_lines(_ONE_MIB_PAYLOAD, newline=newline), newline=newline
    )
    assert len(raw) > LARGE_MESSAGE_THRESHOLD

    source = tmp_path / "large.eml"
    stubbed = parse_eml_bytes(
        raw,
        source=source,
        include_attachment_payloads=False,
        include_inline_data_uris=False,
    )

    monkeypatch.setattr(mime_module, "stub_large_binary_attachments", lambda data, **_: data)
    unstubbed = parse_eml_bytes(
        raw,
        source=source,
        include_attachment_payloads=False,
        include_inline_data_uris=False,
    )

    assert stubbed == unstubbed
    assert stubbed.attachments == ["blob.bin"]
    assert stubbed.attachment_parts == []
    assert stubbed.defects == []
    assert "Plain body text." in stubbed.text_body
    assert stubbed.html_body is not None and "<p>HTML body text.</p>" in stubbed.html_body


def test_nested_multipart_stubs_only_qualifying_attachment(tmp_path: Path) -> None:
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = "alice@example.com"
    msg["To"] = "bob@example.com"
    msg["Subject"] = "Nested stub test"
    msg["Date"] = "Mon, 28 Sep 2026 12:00:00 +0000"
    msg.set_content("Outer plain.")
    msg.add_alternative('<p>Outer <img src="cid:logo1"></p>', subtype="html")
    msg.get_payload()[1].add_related(
        b"\x89PNG\r\n\x1a\nPNGDATA",
        maintype="image",
        subtype="png",
        cid="<logo1>",
        filename="logo.png",
        disposition="inline",
        cte="base64",
    )
    msg.add_attachment(
        _ONE_MIB_PAYLOAD,
        maintype="application",
        subtype="pdf",
        filename="report.pdf",
        cte="base64",
    )
    raw = msg.as_bytes()
    stubbed_raw = stub_large_binary_attachments(
        raw, include_inline_data_uris=True, include_calendar_parts=True
    )
    assert len(stubbed_raw) < 10_000
    assert b"AA==\r\n" in stubbed_raw

    parsed = parse_eml_bytes(
        raw,
        source=tmp_path / "nested.eml",
        include_attachment_payloads=False,
        include_inline_data_uris=True,
    )
    assert parsed.attachments == ["logo.png", "report.pdf"]
    expected_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nPNGDATA").decode("ascii")
    assert parsed.inline_cid_to_data_uri == {
        "logo1": f"data:image/png;base64,{expected_b64}"
    }


def test_include_attachment_payloads_true_never_stubs(tmp_path: Path) -> None:
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = "alice@example.com"
    msg["To"] = "bob@example.com"
    msg["Subject"] = "Full payload"
    msg.set_content("Body.")
    msg.add_attachment(
        _ONE_MIB_PAYLOAD,
        maintype="application",
        subtype="octet-stream",
        filename="exact.bin",
        cte="base64",
    )
    parsed = parse_eml_bytes(
        msg.as_bytes(),
        source=tmp_path / "full.eml",
        include_attachment_payloads=True,
        include_inline_data_uris=False,
    )
    assert len(parsed.attachment_parts) == 1
    assert parsed.attachment_parts[0].payload == _ONE_MIB_PAYLOAD


@pytest.mark.parametrize(
    ("name", "part_headers", "body_override", "include_cids"),
    [
        (
            "corrupt-char",
            "Content-Type: application/octet-stream\nContent-Transfer-Encoding: base64\nContent-Disposition: attachment; filename=\"a.bin\"",
            b"!" + _encoded_lines(b"x" * 220_000),
            True,
        ),
        (
            "bad-padding-middle",
            "Content-Type: application/octet-stream\nContent-Transfer-Encoding: base64\nContent-Disposition: attachment; filename=\"a.bin\"",
            b"AA==" + _encoded_lines(b"x" * 220_000),
            True,
        ),
        (
            "bad-length-mod4",
            "Content-Type: application/octet-stream\nContent-Transfer-Encoding: base64\nContent-Disposition: attachment; filename=\"a.bin\"",
            b"A" * 300_001,
            True,
        ),
        (
            "embedded-boundary",
            "Content-Type: application/octet-stream\nContent-Transfer-Encoding: base64\nContent-Disposition: attachment; filename=\"a.bin\"",
            _encoded_lines(b"x" * 120_000) + b"\r\n--fake-boundary-456\r\n" + _encoded_lines(b"y" * 120_000),
            True,
        ),
        (
            "text-plain",
            "Content-Type: text/plain; charset=utf-8\nContent-Transfer-Encoding: base64\nContent-Disposition: attachment; filename=\"notes.txt\"",
            _encoded_lines(b"x" * 220_000),
            True,
        ),
        (
            "text-calendar",
            "Content-Type: text/calendar; charset=utf-8\nContent-Transfer-Encoding: base64\nContent-Disposition: attachment; filename=\"invite.ics\"",
            _encoded_lines(b"BEGIN:VCALENDAR\r\n" + b"X" * 220_000),
            True,
        ),
        (
            "application-ics",
            "Content-Type: application/ics\nContent-Transfer-Encoding: base64\nContent-Disposition: attachment; filename=\"invite.ics\"",
            _encoded_lines(b"BEGIN:VCALENDAR\r\n" + b"X" * 220_000),
            True,
        ),
        (
            "message-rfc822",
            "Content-Type: message/rfc822\nContent-Transfer-Encoding: base64\nContent-Disposition: attachment; filename=\"fwd.eml\"",
            _encoded_lines(b"Subject: hi\r\n\r\n" + b"X" * 220_000),
            True,
        ),
        (
            "message-delivery-status",
            "Content-Type: message/delivery-status\nContent-Transfer-Encoding: base64\nContent-Disposition: attachment; filename=\"dsn.txt\"",
            _encoded_lines(b"X" * 220_000),
            True,
        ),
        (
            "inline-disposition",
            "Content-Type: image/png\nContent-Transfer-Encoding: base64\nContent-Disposition: inline; filename=\"img.png\"",
            _encoded_lines(b"x" * 220_000),
            False,
        ),
        (
            "missing-disposition",
            "Content-Type: application/octet-stream; name=\"a.bin\"\nContent-Transfer-Encoding: base64",
            _encoded_lines(b"x" * 220_000),
            False,
        ),
        (
            "content-id-when-inline-uris-enabled",
            "Content-Type: image/png\nContent-Transfer-Encoding: base64\nContent-Disposition: attachment; filename=\"img.png\"\nContent-ID: <img1@example.com>",
            _encoded_lines(b"x" * 220_000),
            True,
        ),
        (
            "cte-with-comment",
            "Content-Type: application/octet-stream\nContent-Transfer-Encoding: base64 (note)\nContent-Disposition: attachment; filename=\"a.bin\"",
            _encoded_lines(b"x" * 220_000),
            False,
        ),
        (
            "duplicate-cte",
            "Content-Type: application/octet-stream\nContent-Transfer-Encoding: base64\nContent-Transfer-Encoding: base64\nContent-Disposition: attachment; filename=\"a.bin\"",
            _encoded_lines(b"x" * 220_000),
            False,
        ),
        (
            "content-type-with-comment",
            "Content-Type: application/octet-stream (comment)\nContent-Transfer-Encoding: base64\nContent-Disposition: attachment; filename=\"a.bin\"",
            _encoded_lines(b"x" * 220_000),
            False,
        ),
    ],
)
def test_non_qualifying_parts_are_never_stubbed(
    name: str, part_headers: str, body_override: bytes, include_cids: bool
) -> None:
    raw = _build_multipart_raw(part_headers, body_override)
    assert len(raw) >= LARGE_MESSAGE_THRESHOLD, f"fixture {name} too small"
    result = stub_large_binary_attachments(
        raw, include_inline_data_uris=include_cids, include_calendar_parts=True
    )
    assert result is raw, f"{name} should not have been stubbed"


def test_content_id_attachment_is_stubbed_when_inline_uris_disabled() -> None:
    raw = _build_multipart_raw(
        "Content-Type: image/png\nContent-Transfer-Encoding: base64\n"
        "Content-Disposition: attachment; filename=\"img.png\"\nContent-ID: <img1@example.com>",
        _encoded_lines(b"x" * 220_000),
    )
    result = stub_large_binary_attachments(
        raw, include_inline_data_uris=False, include_calendar_parts=True
    )
    assert result is not raw
    assert b"AA==\r\n" in result


def test_small_message_and_small_part_return_raw_zero_copy() -> None:
    small_raw = _build_multipart_raw(
        "Content-Type: application/octet-stream\nContent-Transfer-Encoding: base64\n"
        "Content-Disposition: attachment; filename=\"small.bin\"",
        _encoded_lines(b"x" * 1024),
    )
    assert len(small_raw) < LARGE_MESSAGE_THRESHOLD
    assert (
        stub_large_binary_attachments(
            small_raw, include_inline_data_uris=False, include_calendar_parts=True
        )
        is small_raw
    )

    small_part_bytes = _encoded_lines(b"x" * 30_000)
    assert len(small_part_bytes) < _MIN_PART_BYTES
    padded_raw = _build_multipart_raw(
        "Content-Type: application/octet-stream\nContent-Transfer-Encoding: base64\n"
        "Content-Disposition: attachment; filename=\"small.bin\"",
        small_part_bytes,
        extra_part=(
            b"--outer-boundary-123\r\nContent-Type: text/plain\r\n\r\n"
            + (b"z" * LARGE_MESSAGE_THRESHOLD)
            + b"\r\n"
        ),
    )
    assert (
        stub_large_binary_attachments(
            padded_raw, include_inline_data_uris=False, include_calendar_parts=True
        )
        is padded_raw
    )


def test_strict_base64_handles_cross_chunk_padding() -> None:
    # Align "==" so it straddles the 1 MiB chunk boundary.
    prefix = b"A" * (1024 * 1024 - 1)
    assert _is_strict_base64(prefix + b"==", 0, len(prefix) + 2) is False  # length % 4 == 1
    aligned = b"A" * (1024 * 1024 + 2) + b"=="
    assert _is_strict_base64(aligned, 0, len(aligned)) is True
    split_pad = b"A" * (1024 * 1024 - 1) + b"==" + b"A" * 0
    assert len(split_pad) == 1024 * 1024 + 1
    padded_exact = b"A" * (1024 * 1024 - 1) + b"==="
    assert _is_strict_base64(padded_exact, 0, len(padded_exact)) is False


def test_mailparser_419_ghsa_q694_cte_comment_preserves_attachment(tmp_path: Path) -> None:
    payload = b"hello-attachment-bytes"
    raw = (
        b"From: alice@example.com\r\n"
        b"To: bob@example.com\r\n"
        b"Subject: CTE comment\r\n"
        b"Date: Mon, 28 Sep 2026 12:00:00 +0000\r\n"
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="b1"\r\n'
        b"\r\n"
        b"--b1\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n"
        b"\r\n"
        b"Body text.\r\n"
        b"--b1\r\n"
        b'Content-Type: application/octet-stream; name="note.bin"\r\n'
        b"Content-Transfer-Encoding: base64 (comment)\r\n"
        b'Content-Disposition: attachment; filename="note.bin"\r\n'
        b"\r\n"
        + base64.b64encode(payload)
        + b"\r\n--b1--\r\n"
    )
    parsed = parse_eml_bytes(raw, source=tmp_path / "cte-comment.eml")
    assert parsed.attachments == ["note.bin"]
    assert len(parsed.attachment_parts) == 1
    assert parsed.attachment_parts[0].payload == payload


def test_mailparser_419_ghsa_8fcv_content_type_comment_preserves_html(tmp_path: Path) -> None:
    raw = (
        b"From: alice@example.com\r\n"
        b"To: bob@example.com\r\n"
        b"Subject: Content-Type comment\r\n"
        b"Date: Mon, 28 Sep 2026 12:00:00 +0000\r\n"
        b"MIME-Version: 1.0\r\n"
        b"Content-Type: text/html (comment); charset=utf-8\r\n"
        b"\r\n"
        b"<p>Commented HTML body.</p>\r\n"
    )
    parsed = parse_eml_bytes(raw, source=tmp_path / "ct-comment.eml")
    assert parsed.html_body is not None
    assert parsed.html_body.strip() == "<p>Commented HTML body.</p>"


def test_include_attachment_payloads_true_stubs_and_restores_exact_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dead_letter.core._mime_stub import stub_large_binary_attachments_with_spans
    from dead_letter.core import convert_to_bundle

    payload_a = bytes(range(256)) * 2048  # 512 KiB
    payload_b = bytes(range(255, -1, -1)) * 1024  # 256 KiB
    corrupt_body = b"!" + _encoded_lines(b"z" * 120_000)

    b = b"multi-stub-boundary"
    raw = (
        b"From: alice@example.com\r\n"
        b"To: bob@example.com\r\n"
        b"Subject: Multi stub bundle parity\r\n"
        b"Date: Mon, 28 Sep 2026 12:00:00 +0000\r\n"
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="' + b + b'"\r\n\r\n'
        b"--" + b + b"\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nBody text.\r\n"
        b"--" + b + b"\r\n"
        b'Content-Type: application/octet-stream; name="a.bin"\r\n'
        b"Content-Transfer-Encoding: base64\r\n"
        b'Content-Disposition: attachment; filename="a.bin"\r\n\r\n'
        + _encoded_lines(payload_a) + b"\r\n"
        b"--" + b + b"\r\n"
        b'Content-Type: application/pdf; name="b.pdf"\r\n'
        b"Content-Transfer-Encoding: base64\r\n"
        b'Content-Disposition: attachment; filename="b.pdf"\r\n\r\n'
        + _encoded_lines(payload_b) + b"\r\n"
        b"--" + b + b"\r\n"
        b'Content-Type: application/octet-stream; name="corrupt.bin"\r\n'
        b"Content-Transfer-Encoding: base64\r\n"
        b'Content-Disposition: attachment; filename="corrupt.bin"\r\n\r\n'
        + corrupt_body + b"\r\n"
        b"--" + b + b"--\r\n"
    )
    source = tmp_path / "bundle_parity.eml"
    source.write_bytes(raw)

    observed_spans: list[int] = []

    def recording_stub(data: bytes, **kwargs: bool) -> tuple[bytes, dict[bytes, tuple[int, int]]]:
        stubbed, spans = stub_large_binary_attachments_with_spans(data, **kwargs)
        observed_spans.append(len(spans))
        return stubbed, spans

    monkeypatch.setattr(mime_module, "stub_large_binary_attachments_with_spans", recording_stub)
    stubbed_parsed = parse_eml_bytes(
        raw, source=source, include_attachment_payloads=True, include_inline_data_uris=False
    )
    assert observed_spans == [2]

    monkeypatch.setattr(
        mime_module, "stub_large_binary_attachments_with_spans", lambda data, **_: (data, {})
    )
    unstubbed_parsed = parse_eml_bytes(
        raw, source=source, include_attachment_payloads=True, include_inline_data_uris=False
    )
    assert stubbed_parsed == unstubbed_parsed
    assert [p.payload for p in stubbed_parsed.attachment_parts[:2]] == [payload_a, payload_b]

    monkeypatch.setattr(
        mime_module, "stub_large_binary_attachments_with_spans", stub_large_binary_attachments_with_spans
    )
    bundle = convert_to_bundle(source, bundle_root=tmp_path / "out", source_handling="copy")
    assert bundle.success, bundle.error
    by_name = {p.name: p.read_bytes() for p in bundle.attachments}
    assert by_name["a.bin"] == payload_a
    assert by_name["b.pdf"] == payload_b


def test_stub_with_spans_uses_unique_random_markers_and_zero_copy_on_small() -> None:
    from dead_letter.core._mime_stub import stub_large_binary_attachments_with_spans

    small = b"Subject: s\r\n\r\nhi\r\n"
    out_small, spans_small = stub_large_binary_attachments_with_spans(
        small, include_inline_data_uris=False, include_calendar_parts=False
    )
    assert out_small is small
    assert spans_small == {}

    raw = _build_multipart_raw(
        'Content-Type: application/octet-stream; name="blob.bin"\n'
        "Content-Transfer-Encoding: base64\n"
        'Content-Disposition: attachment; filename="blob.bin"',
        _encoded_lines(_ONE_MIB_PAYLOAD),
    )
    out1, spans1 = stub_large_binary_attachments_with_spans(
        raw, include_inline_data_uris=False, include_calendar_parts=False
    )
    out2, spans2 = stub_large_binary_attachments_with_spans(
        raw, include_inline_data_uris=False, include_calendar_parts=False
    )
    assert len(spans1) == len(spans2) == 1
    m1, m2 = next(iter(spans1)), next(iter(spans2))
    assert len(m1) == 18 and m1.startswith(b"\x00DLSTUB:")
    assert m1 != m2
    assert base64.b64encode(m1) + b"\r\n" in out1
    assert base64.b64encode(m2) + b"\r\n" in out2


_BLOB_HEADERS = (
    'Content-Type: application/octet-stream; name="blob.bin"\n'
    "Content-Transfer-Encoding: base64\n"
    'Content-Disposition: attachment; filename="blob.bin"'
)


class _FindRecorder(bytes):
    """``bytes`` that records how many bytes each ``find`` call may examine."""

    scanned: int

    def find(  # type: ignore[override]
        self, sub: bytes, start: int = 0, end: int | None = None, /
    ) -> int:
        stop = len(self) if end is None else end
        self.scanned = getattr(self, "scanned", 0) + max(stop - start, 0)
        return super().find(sub, start, stop)


def _reference_split_headers(raw: bytes, start: int, end: int) -> tuple[bytes, int] | None:
    """Original semantics: the earlier of two unbounded blank-line searches."""
    crlf_pos = raw.find(b"\r\n\r\n", start, end)
    lf_pos = raw.find(b"\n\n", start, end)
    found = [(p, p + n) for p, n in ((crlf_pos, 4), (lf_pos, 2)) if p != -1]
    if not found:
        return None
    header_end, body_start = min(found)
    block = raw[start:header_end]
    return (block, body_start) if _is_clean_ascii_headers(block) else None


def _reference_strict_base64(data: bytes) -> bool:
    compact = re.sub(rb"[ \t\r\n]", b"", data)
    return (
        len(compact) > 0
        and len(compact) % 4 == 0
        and re.fullmatch(rb"[A-Za-z0-9+/]*={0,2}", compact) is not None
    )


@pytest.mark.parametrize("newline", [b"\r\n", b"\n"], ids=["crlf", "lf"])
def test_large_attachment_span_is_exact_and_header_split_never_scans_body(newline: bytes) -> None:
    body = _encoded_lines(_ONE_MIB_PAYLOAD, newline=newline)
    raw = _build_multipart_raw(_BLOB_HEADERS, body, newline=newline)
    body_start = raw.index(body)
    expected = [(body_start, body_start + len(body))]
    assert _find_stub_spans(raw, include_inline_data_uris=False) == expected

    part_start = raw.index(b"Content-Type: application/octet-stream")
    for start, end in ((0, len(raw)), (part_start, expected[0][1])):
        recorder = _FindRecorder(raw)
        assert _split_headers(recorder, start, end) == _reference_split_headers(raw, start, end)
        assert 0 < recorder.scanned <= 4 * stub_module._HEADER_WINDOW_BYTES


@pytest.mark.parametrize("window", [4, 5, 7, 4096])
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (b"X\n\r\nbody", None),
        (b"X\r\n\nbody", None),  # LF terminator found, but leaves a bare trailing CR
        (b"\n\nbody", None),
        (b"\r\n\r\nbody", None),
        (b"X: 1\r\n\r\nbody", (b"X: 1", 8)),
        (b"X: 1\n\nbody", (b"X: 1", 6)),
        (b"X: 1\r\nY: 2\n\nb\r\n\r\n", (b"X: 1\r\nY: 2", 12)),
        (b"X: 1\nY: 2\r\n\r\nb\n\n", (b"X: 1\nY: 2", 13)),
        (b"X: 1\n\r\nbody\n\nrest", (b"X: 1\n\r\nbody", 13)),
        (b"X: 1\r\n\r", None),
        (b"X: 1\n", None),
        (b"", None),
    ],
)
def test_split_headers_edge_cases(
    monkeypatch: pytest.MonkeyPatch,
    window: int,
    raw: bytes,
    expected: tuple[bytes, int] | None,
) -> None:
    monkeypatch.setattr(stub_module, "_HEADER_WINDOW_BYTES", window)
    assert _reference_split_headers(raw, 0, len(raw)) == expected
    assert _split_headers(raw, 0, len(raw)) == expected


@pytest.mark.parametrize("window", [4, 5, 7])
def test_split_headers_matches_reference_exhaustively(
    monkeypatch: pytest.MonkeyPatch, window: int
) -> None:
    monkeypatch.setattr(stub_module, "_HEADER_WINDOW_BYTES", window)
    for size in range(9):
        for combo in itertools.product(b"X\r\n", repeat=size):
            # Surrounding newlines must stay invisible outside [start, end).
            raw = b"\r\n" + bytes(combo) + b"\n\n"
            start, end = 2, 2 + size
            assert _split_headers(raw, start, end) == _reference_split_headers(raw, start, end), raw


def test_mixed_blank_line_is_never_accepted_as_part_header_terminator() -> None:
    body = _encoded_lines(_ONE_MIB_PAYLOAD)
    raw = _build_multipart_raw(_BLOB_HEADERS, body)
    mixed = raw.replace(b"\r\n\r\n" + body, b"\n\r\n" + body)
    assert mixed != raw
    assert _find_stub_spans(raw, include_inline_data_uris=False) != []
    assert _find_stub_spans(mixed, include_inline_data_uris=False) == []


@pytest.mark.parametrize("chunk_bytes", [1, 5, 7, 8])
def test_strict_base64_matches_reference_across_chunk_boundaries(
    monkeypatch: pytest.MonkeyPatch, chunk_bytes: int
) -> None:
    monkeypatch.setattr(stub_module, "_CHUNK_BYTES", chunk_bytes)
    monkeypatch.setattr(stub_module, "_MIN_PART_BYTES", 0)

    cases: list[bytes] = [b"", b" \r\n\t", b"=", b"==", b"====", b"AA==", b"AAA=", b"A===", b"AA= ="]
    for length, pads, gap, tail in itertools.product(
        range(18), range(4), (b"", b"\r\n", b" \t \r\n  \r\n"), (b"", b"\r\n", b"A", b"-", b"=", b"\n" * 9 + b"=")
    ):
        cases.append(b"Qz+/"[: length % 4] + b"Ab9/" * (length // 4) + gap + gap.join([b"="] * pads) + tail)
    for byte in range(256):
        for offset in (0, 4, 7, 11):
            data = bytearray(b"QUJDREVGR0hJ")
            data[offset] = byte
            cases.append(bytes(data))
    rng = random.Random(21)
    for _ in range(5_000):
        cases.append(bytes(rng.choices(b"Az9+/=\r\n \t-", (8, 8, 8, 4, 4, 1, 2, 2, 1, 1, 0.3), k=rng.randrange(30))))

    verdicts = set()
    for data in cases:
        expected = _reference_strict_base64(data)
        verdicts.add(expected)
        # Out-of-range neighbours must not influence the verdict.
        raw = b"-=" + data + b"=-"
        assert _is_strict_base64(raw, 2, 2 + len(data)) is expected, data
    assert verdicts == {True, False}


def test_strict_base64_rejects_parts_below_minimum_size() -> None:
    data = b"A" * _MIN_PART_BYTES
    assert _is_strict_base64(data, 0, len(data)) is True
    assert _is_strict_base64(data, 4, len(data)) is False
