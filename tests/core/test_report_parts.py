"""Report parts and other message/* parts never reach the outer body (#381).

Delivery, disposition and feedback reports are attachments with their exact
decoded bytes and render as fenced field listings in MIME order next to
attached messages. Returned headers, fragments, external bodies and unknown
message/* parts are attachments only. All fixtures are synthetic.
"""

from __future__ import annotations

import base64
import json
import re
import socket
import subprocess
import sys
import textwrap
from email import policy
from email.parser import BytesParser
from pathlib import Path

import pytest
import yaml
from markdown_it import MarkdownIt

from dead_letter.core import ConvertOptions, convert, convert_mbox
from dead_letter.core._pipeline import (
    _build_pipeline_snapshot,
    _build_rendered_markdown,
    _planned_attachment_names,
    convert_to_bundle_with_diagnostics,
)
from dead_letter.core.hidden_text import REASON_UNICODE_TAG
from dead_letter.core.mime import parse_eml_bytes
from dead_letter.core.render import (
    MAX_REPORT_BLOCKS,
    MAX_REPORT_FIELD_NAME,
    MAX_REPORT_FIELD_VALUE,
    MAX_REPORT_FIELDS_PER_BLOCK,
    MAX_REPORT_SECTIONS,
    MAX_REPORT_TEXT_BYTES,
    render_report_sections,
)
from dead_letter.core.types import ReportPart, ThreadMode

_COVER = b"Content-Type: text/plain\r\n\r\nCover note."
_SECOND = b"Content-Type: text/plain\r\n\r\nSecond note."
_ICS = (
    b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:synthetic\r\n"
    b"SUMMARY:Planning\r\nEND:VEVENT\r\nEND:VCALENDAR"
)
_ENCODINGS = ["7bit", "8bit", "quoted-printable", "base64"]
_MARKDOWN = MarkdownIt("commonmark")

# Two blocks each, with folded lines, so every block and fold is checked.
_DSN = (
    b"Reporting-MTA: dns; mx.example.com\r\n"
    b"Arrival-Date: Mon, 2 Mar 2026 10:00:00\r\n"
    b" +0000\r\n"
    b"\r\n"
    b"Final-Recipient: rfc822; nobody@example.net\r\n"
    b"Action: failed\r\n"
    b"Status: 5.1.1\r\n"
    b"Diagnostic-Code: smtp; 550 5.1.1 The account you tried to reach\r\n"
    b"\tdoes not exist\r\n"
)
_DSN_LINES = [
    "Reporting-MTA: dns; mx.example.com",
    "Arrival-Date: Mon, 2 Mar 2026 10:00:00 +0000",
    "",
    "Final-Recipient: rfc822; nobody@example.net",
    "Action: failed",
    "Status: 5.1.1",
    "Diagnostic-Code: smtp; 550 5.1.1 The account you tried to reach does not exist",
]
_MDN = (
    b"Reporting-UA: mua.example.com; Example Mail\r\n"
    b"Original-Message-ID: <original@example.com>\r\n"
    b"\r\n"
    b"Final-Recipient: rfc822; reader@example.net\r\n"
    b"Disposition: manual-action/MDN-sent-manually;\r\n"
    b"  displayed\r\n"
)
_MDN_LINES = [
    "Reporting-UA: mua.example.com; Example Mail",
    "Original-Message-ID: <original@example.com>",
    "",
    "Final-Recipient: rfc822; reader@example.net",
    "Disposition: manual-action/MDN-sent-manually; displayed",
]
_ARF = (
    b"Feedback-Type: abuse\r\n"
    b"User-Agent: SyntheticFeedback/1.0\r\n"
    b"Version: 1\r\n"
    b"\r\n"
    b"Original-Mail-From: <sender@example.net>\r\n"
    b"Arrival-Date: Thu, 8 Mar 2026 14:00:00\r\n"
    b" +0000\r\n"
    b"Source-IP: 192.0.2.1\r\n"
)
_ARF_LINES = [
    "Feedback-Type: abuse",
    "User-Agent: SyntheticFeedback/1.0",
    "Version: 1",
    "",
    "Original-Mail-From: <sender@example.net>",
    "Arrival-Date: Thu, 8 Mar 2026 14:00:00 +0000",
    "Source-IP: 192.0.2.1",
]
_REPORTS = {
    "message/delivery-status": ("## Delivery report", "delivery-status.txt", _DSN, _DSN_LINES),
    "message/global-delivery-status": ("## Delivery report", "delivery-status.txt", _DSN, _DSN_LINES),
    "message/disposition-notification": (
        "## Disposition notification", "disposition-notification.txt", _MDN, _MDN_LINES,
    ),
    "message/global-disposition-notification": (
        "## Disposition notification", "disposition-notification.txt", _MDN, _MDN_LINES,
    ),
    "message/feedback-report": ("## Feedback report", "feedback-report.txt", _ARF, _ARF_LINES),
}
# Only 8-bit-capable encodings carry the non-ASCII field.
_NON_ASCII = b"X-Note: caf\xc3\xa9 = d\xc3\xa9j\xc3\xa0 vu\r\n"


def _qp(payload: bytes) -> bytes:
    """Quoted-printable with CRLF hard breaks and one soft break per long line."""
    lines = []
    for line in payload.split(b"\r\n"):
        encoded = "".join(
            chr(byte) if 33 <= byte <= 126 and byte != 61 or byte in (9, 32) else f"={byte:02X}"
            for byte in line
        ).encode("ascii")
        if encoded[-1:] in (b" ", b"\t"):
            encoded = encoded[:-1] + f"={encoded[-1]:02X}".encode("ascii")
        if len(encoded) > 40:
            cut = 30 if encoded[28:30].find(b"=") < 0 else 27
            encoded = encoded[:cut] + b"=\r\n" + encoded[cut:]
        lines.append(encoded)
    return b"\r\n".join(lines)


def _encode(cte: str, payload: bytes) -> bytes:
    if cte == "base64":
        return base64.encodebytes(payload).replace(b"\n", b"\r\n")
    if cte == "quoted-printable":
        return _qp(payload)
    return payload


def _part(kind: str, payload: bytes, *, cte: str = "7bit", headers: bytes = b"") -> bytes:
    return (
        f"Content-Type: {kind}\r\nContent-Transfer-Encoding: {cte}\r\n".encode()
        + headers + b"\r\n" + _encode(cte, payload)
    )


def _multipart(*parts: bytes, subtype: str = "mixed", boundary: str = "outside") -> bytes:
    return (
        b"From: Mail Delivery <postmaster@example.org>\r\nTo: dana@example.com\r\n"
        b"Subject: Undeliverable\r\nDate: Mon, 02 Mar 2026 10:00:00 +0000\r\nMIME-Version: 1.0\r\n"
        + f"Content-Type: multipart/{subtype}; boundary={boundary}\r\n\r\n".encode()
        + b"".join(f"--{boundary}\r\n".encode() + part + b"\r\n" for part in parts)
        + f"--{boundary}--\r\n".encode()
    )


def _divergent(declaration: bytes, boundary: bytes, *parts: bytes) -> bytes:
    """A multipart whose boundary only mail-parser's recovery reads."""
    return (
        b"Content-Type: multipart/mixed; boundary=" + declaration + b"\r\n\r\n"
        + b"".join(b"--" + boundary + b"\r\n" + part + b"\r\n" for part in parts)
        + b"--" + boundary + b"--"
    )


def _stdlib_types(raw: bytes) -> list[str]:
    return [part.get_content_type() for part in BytesParser(policy=policy.default).parsebytes(raw).walk()]


def _render(tmp_path: Path, raw: bytes, **options: object) -> tuple[str, dict, dict | None]:
    source = tmp_path / "report.eml"
    source.write_bytes(raw)
    result, _parsed, rendered, diagnostics = _build_rendered_markdown(source, ConvertOptions(**options))
    assert result.success
    return rendered.body, rendered.front_matter, diagnostics


def _bundle(tmp_path: Path, raw: bytes, **options: object):
    source = tmp_path / "report.eml"
    source.write_bytes(raw)
    result, diagnostics = convert_to_bundle_with_diagnostics(
        source, bundle_root=tmp_path / "out", source_handling="copy", options=ConvertOptions(**options),
    )
    assert result.success, result.error
    _, front, body = result.markdown.read_text(encoding="utf-8").split("---\n", 2)
    return result, diagnostics, yaml.safe_load(front), body.strip()


def _fences(body: str) -> list:
    return [token for token in _MARKDOWN.parse(body) if token.type == "fence"]


def _dsn_with(*blocks: bytes) -> bytes:
    return b"\r\n".join(blocks)


def _inline_types(body: str) -> set[str]:
    tokens = _MARKDOWN.parse(body)
    return {token.type for token in tokens} | {child.type for token in tokens for child in (token.children or ())}


_ACTIVE_MARKDOWN = {"link_open", "image", "em_open", "strong_open", "html_inline", "html_block"}
# One report section: heading, fence of any length, fenced fields, optional note.
_REPORT_SECTION_RE = re.compile(
    r"## Delivery report\n\n(`{3,})text\n.*?\n\1(?:\n\nReport truncated[^\n]*)?", re.DOTALL,
)


def _report_text_bytes(body: str) -> int:
    """UTF-8 bytes of every report section in ``body``, separators included."""
    return sum(len(match.group(0).encode("utf-8")) + 2 for match in _REPORT_SECTION_RE.finditer(body))


def _truncated_dsn(recipient: str, fields: int = MAX_REPORT_FIELDS_PER_BLOCK + 10) -> bytes:
    """A DSN whose first block passes the per-block field limit."""
    return b"".join(f"X-Field-{i}: v\r\n".encode() for i in range(fields)) + (
        f"\r\nFinal-Recipient: rfc822; {recipient}\r\n".encode()
    )


def _forward(inner: bytes) -> bytes:
    return b"Content-Type: message/rfc822\r\n\r\n" + inner


# --- body isolation, exact bytes and rendering for every report type --------


@pytest.mark.parametrize("cte", _ENCODINGS)
@pytest.mark.parametrize("kind", sorted(_REPORTS))
@pytest.mark.parametrize("tree", ["stdlib", "fallback"])
def test_report_part_is_isolated_decoded_exactly_and_rendered(tmp_path, tree, kind, cte):
    heading, name, base, lines = _REPORTS[kind]
    payload = base if cte == "7bit" else base + _NON_ASCII
    expected = lines if cte == "7bit" else [*lines, "X-Note: café = déjà vu"]
    report = _part(kind, payload, cte=cte)
    if tree == "stdlib":
        raw = _multipart(_COVER, report, subtype="report; report-type=delivery-status")
        notes = ["Cover note."]
    else:
        raw = _multipart(_COVER, _divergent(b"C D", b"C D", _SECOND, report))
        notes = ["Cover note.", "Second note."]
        # Only mail-parser's boundary recovery sees the report part.
        assert kind not in _stdlib_types(raw)

    parsed = parse_eml_bytes(raw, source=tmp_path / "parsed.eml")
    assert parsed.text_body.splitlines() == notes
    assert [(p.filename, p.content_type, p.payload) for p in parsed.attachment_parts] == [(name, kind, payload)]
    assert [(r.content_type, r.filename, r.payload) for r in parsed.report_parts] == [(kind, name, payload)]

    body, front, _ = _render(tmp_path, raw)
    outer, separator, section = body.partition(f"\n\n{heading}\n\n")
    assert separator
    assert [line for line in outer.splitlines() if line] == notes
    assert section == "```text\n" + "\n".join(expected) + "\n```"
    assert front["attachments"] == [name]
    assert "thread_messages" not in front


def test_bundle_writes_the_report_attachment_byte_for_byte(tmp_path):
    payload = _DSN + _NON_ASCII
    raw = _multipart(_COVER, _part("message/delivery-status", payload, cte="base64"))
    result, diag, front, body = _bundle(tmp_path, raw)
    assert [(p.name, p.read_bytes()) for p in result.attachments] == [("delivery-status.txt", payload)]
    assert front["attachments"] == ["delivery-status.txt"]
    assert diag["attachments"] == {"referenced": 1, "retained": 1}
    assert body.startswith("Cover note.\n\n## Delivery report\n\n```text\nReporting-MTA:")


# --- malformed boundaries ------------------------------------------------------


@pytest.mark.parametrize(("declaration", "boundary"), [(b"C D", b"C D"), (b'"C\xe9"', b"C\xe9")])
@pytest.mark.parametrize("disposition", [b"", b"Content-Disposition: attachment\r\n"])
def test_malformed_boundary_keeps_both_notes_once_and_the_fragment_as_attachment_only(
    tmp_path, declaration, boundary, disposition,
):
    fragment = b"Subject: Part 1 of 2\r\n\r\nFRAGMENT_TEXT_MUST_NOT_RENDER"
    raw = _multipart(_COVER, _divergent(
        declaration, boundary, _SECOND,
        b'Content-Type: message/partial; id="frag@example.com"; number=1; total=2\r\n'
        + disposition + b"\r\n" + fragment,
    ))
    assert "message/partial" not in _stdlib_types(raw)

    parsed = parse_eml_bytes(raw, source=tmp_path / "parsed.eml")
    assert parsed.text_body.splitlines() == ["Cover note.", "Second note."]
    assert parsed.report_parts == []

    result, diag, front, body = _bundle(tmp_path, raw)
    assert body.count("Cover note.") == 1
    assert body.count("Second note.") == 1
    assert "FRAGMENT_TEXT" not in body
    assert "##" not in body
    assert front["attachments"] == ["message-fragment.txt"]
    assert [(p.name, p.read_bytes()) for p in result.attachments] == [("message-fragment.txt", fragment)]
    assert diag["attachments"] == {"referenced": 1, "retained": 1}


def test_malformed_boundary_forward_text_stays_out_of_the_body(tmp_path):
    inner = b"From: Sam <sam@example.com>\r\nSubject: Recovered\r\n\r\nRECOVERED_FORWARD_TEXT"
    raw = _multipart(_COVER, _divergent(
        b"C D", b"C D", _SECOND, b"Content-Type: message/rfc822\r\n\r\n" + inner,
    ))
    body, front, _ = _render(tmp_path, raw)
    outer = body.partition("\n\n## ")[0]
    assert [line for line in outer.splitlines() if line] == ["Cover note.", "Second note."]
    assert body.count("RECOVERED_FORWARD_TEXT") == 1
    assert "## Attached message from Sam sam@example.com — Recovered" in body
    assert front["attachments"] == ["recovered.eml"]


_EPILOGUE_FRAGMENT = b"Subject: F\r\n\r\nEPILOGUE_FRAGMENT"


def _epilogue_message(*, sibling_dsn: bool) -> bytes:
    """Parts after the root close delimiter, which only mail-parser's recovery reads."""
    sibling = b"--b\r\n" + _part("message/delivery-status", _DSN) + b"\r\n" if sibling_dsn else b""
    return (
        b"From: a@example.org\r\nSubject: s\r\nContent-Type: multipart/mixed; boundary=b\r\n\r\n"
        b"--b\r\nContent-Type: text/plain\r\n\r\nCover note.\r\n" + sibling + b"--b--\r\n"
        b"--b\r\nContent-Type: text/plain\r\n\r\nEpilogue note.\r\n"
        b"--b\r\nContent-Type: message/partial; id=x; number=1\r\n\r\n" + _EPILOGUE_FRAGMENT + b"\r\n--b--\r\n"
    )


@pytest.mark.parametrize("sibling_dsn", [False, True])
def test_epilogue_recovered_parts_keep_their_note_and_fragment(tmp_path, sibling_dsn):
    # F1: mail-parser rebuilds these parts from the root epilogue; no Message
    # tree holds them. A sibling report before the close must not hide them.
    raw = _epilogue_message(sibling_dsn=sibling_dsn)
    assert "message/partial" not in _stdlib_types(raw)
    expected = [("message-fragment.txt", "message/partial", _EPILOGUE_FRAGMENT)]
    if sibling_dsn:
        expected.insert(0, ("delivery-status.txt", "message/delivery-status", _DSN))

    parsed = parse_eml_bytes(raw, source=tmp_path / "parsed.eml")
    assert parsed.text_body.splitlines() == ["Cover note.", "Epilogue note."]
    assert [(p.filename, p.content_type, p.payload) for p in parsed.attachment_parts] == expected
    assert [r.filename for r in parsed.report_parts] == (["delivery-status.txt"] if sibling_dsn else [])

    result, diag, front, body = _bundle(tmp_path, raw)
    outer = body.partition("\n\n## ")[0]
    assert [line for line in outer.splitlines() if line] == ["Cover note.", "Epilogue note."]
    assert body.count("Epilogue note.") == 1
    assert "EPILOGUE_FRAGMENT" not in body
    assert body.count("## Delivery report") == int(sibling_dsn)
    assert front["attachments"] == [name for name, _, _ in expected]
    assert [(path.name, path.read_bytes()) for path in result.attachments] == [
        (name, payload) for name, _, payload in expected
    ]
    assert diag["attachments"] == {"referenced": len(expected), "retained": len(expected)}


def test_epilogue_note_stays_when_the_body_is_scoped_for_its_charset(tmp_path):
    # F1: a legacy charset also makes the body be decoded part by part; the
    # note recovered from the epilogue is still shown, once.
    raw = (
        b"From: a@example.org\r\nSubject: s\r\nContent-Type: multipart/mixed; boundary=b\r\n\r\n"
        b"--b\r\nContent-Type: text/plain; charset=iso-8859-1\r\nContent-Transfer-Encoding: 8bit\r\n\r\n"
        b"Cover caf\xe9.\r\n--b--\r\n"
        b"--b\r\nContent-Type: text/plain\r\n\r\nEpilogue note.\r\n--b--\r\n"
    )
    parsed = parse_eml_bytes(raw, source=tmp_path / "parsed.eml")
    assert parsed.text_body.splitlines() == ["Cover café.", "Epilogue note."]
    assert parsed.attachments == []


def test_epilogue_valid_chunks_survive_mismatched_sibling_subtree(tmp_path):
    # F1 (g2): matching epilogue chunks independently keeps valid epilogue
    # spans even when another epilogue span disagrees between parsers.
    nested = _divergent(
        b"C D",
        b"C D",
        _SECOND,
        b'Content-Type: message/partial; id=x; number=1\r\n\r\n' + _EPILOGUE_FRAGMENT,
    )
    raw = (
        b"From: a@example.org\r\nSubject: s\r\nContent-Type: multipart/mixed; boundary=b\r\n\r\n"
        b"--b\r\nContent-Type: text/plain\r\n\r\nCover note.\r\n"
        b"--b\r\n" + _part("message/delivery-status", _DSN) + b"\r\n--b--\r\n"
        b"--b\r\nContent-Type: text/plain\r\n\r\nEpilogue note.\r\n"
        b"--b\r\n" + nested + b"\r\n--b--\r\n"
    )
    parsed = parse_eml_bytes(raw, source=tmp_path / "parsed.eml")
    assert parsed.text_body.splitlines() == ["Cover note.", "Epilogue note.", "Second note."]
    assert [(p.filename, p.content_type) for p in parsed.attachment_parts] == [
        ("delivery-status.txt", "message/delivery-status"),
        ("message-fragment.txt", "message/partial"),
    ]


def test_digest_epilogue_continuation_keeps_attached_messages(tmp_path):
    # F1 (g2): multipart/digest epilogue continuations keep explicit
    # message/rfc822 children recovered by mail-parser.
    first = b"From: One <one@example.com>\r\nSubject: Digest one\r\n\r\nDIGEST_ONE\r\n"
    second = b"From: Two <two@example.com>\r\nSubject: Digest two\r\n\r\nDIGEST_TWO\r\n"
    raw = (
        b"From: digest@example.org\r\nSubject: Digest\r\n"
        b"Content-Type: multipart/digest; boundary=d\r\n\r\n"
        b"--d\r\nContent-Type: message/rfc822\r\n\r\n" + first + b"\r\n--d--\r\n"
        b"--d\r\nContent-Type: message/rfc822\r\n\r\n" + second + b"\r\n--d--\r\n"
    )
    parsed = parse_eml_bytes(raw, source=tmp_path / "parsed.eml")
    assert [m.subject for m in parsed.embedded_messages] == ["Digest one", "Digest two"]
    body, front, _ = _render(tmp_path, raw)
    assert "DIGEST_ONE" in body and "DIGEST_TWO" in body
    assert front["attachments"] == ["digest-one.eml", "digest-two.eml"]


def test_alternative_epilogue_continuation_picks_preferred_html_only(tmp_path):
    # F1 (g2): a multipart/alternative epilogue HTML part replaces the plain
    # text alternative instead of rendering both editions together.
    raw = (
        b"From: a@example.org\r\nSubject: Alt\r\n"
        b"Content-Type: multipart/alternative; boundary=alt\r\n\r\n"
        b"--alt\r\nContent-Type: text/plain\r\n\r\nPLAIN_EDITION\r\n--alt--\r\n"
        b"--alt\r\nContent-Type: text/html\r\n\r\n<p>HTML_EDITION</p>\r\n--alt--\r\n"
    )
    body, _, _ = _render(tmp_path, raw)
    assert "HTML_EDITION" in body
    assert "PLAIN_EDITION" not in body


_REVERSED_FRAGMENT = b"Subject: Part 1 of 2\r\n\r\nREVERSED_FRAGMENT_TEXT"


@pytest.mark.parametrize("sibling_dsn", [False, True])
def test_stdlib_recovered_branch_survives_a_sibling_report(tmp_path, sibling_dsn):
    # F2: the nested boundary is declared `C D` but delimited by `C`, so only
    # the stdlib parser reads its parts. mail-parser's tree, which also holds
    # the sibling report, must not replace that branch.
    partial = b'Content-Type: message/partial; id="frag@example.com"; number=1; total=2\r\n\r\n'
    nested = _divergent(b"C D", b"C", _SECOND, partial + _REVERSED_FRAGMENT)
    parts = [_COVER, nested] + ([_part("message/delivery-status", _DSN)] if sibling_dsn else [])
    raw = _multipart(*parts)
    assert "message/partial" in _stdlib_types(raw)
    expected = [("message-fragment.txt", "message/partial", _REVERSED_FRAGMENT)]
    if sibling_dsn:
        expected.append(("delivery-status.txt", "message/delivery-status", _DSN))

    parsed = parse_eml_bytes(raw, source=tmp_path / "parsed.eml")
    assert parsed.text_body.splitlines() == ["Cover note.", "Second note."]
    assert [(p.filename, p.content_type, p.payload) for p in parsed.attachment_parts] == expected

    result, _, front, body = _bundle(tmp_path, raw)
    outer = body.partition("\n\n## ")[0]
    assert [line for line in outer.splitlines() if line] == ["Cover note.", "Second note."]
    assert "REVERSED_FRAGMENT_TEXT" not in body
    assert body.count("## Delivery report") == int(sibling_dsn)
    assert front["attachments"] == [name for name, _, _ in expected]
    assert [(path.name, path.read_bytes()) for path in result.attachments] == [
        (name, payload) for name, _, payload in expected
    ]


def test_each_divergent_branch_keeps_the_reading_that_recovers_it(tmp_path):
    # F2: one branch only the stdlib parser reads, another only mail-parser
    # reads; both keep their notes and isolated parts, in MIME order.
    partial = b'Content-Type: message/partial; id="frag@example.com"; number=1; total=2\r\n\r\n'
    headers = b"Content-Type: text/rfc822-headers\r\n\r\nSubject: Original\r\n"
    third = b"Content-Type: text/plain\r\n\r\nThird note."
    raw = _multipart(
        _COVER,
        _divergent(b"C D", b"C", _SECOND, partial + _REVERSED_FRAGMENT),
        _divergent(b"E F", b"E F", third, headers),
        _part("message/delivery-status", _DSN),
    )
    parsed = parse_eml_bytes(raw, source=tmp_path / "parsed.eml")
    assert parsed.text_body.splitlines() == ["Cover note.", "Second note.", "Third note."]
    assert [(p.filename, p.payload) for p in parsed.attachment_parts] == [
        ("message-fragment.txt", _REVERSED_FRAGMENT),
        ("original-headers.txt", b"Subject: Original\r\n"),
        ("delivery-status.txt", _DSN),
    ]


# --- MIME order with attached messages, calendars and digests ---------------

_RETURNED = (
    b"From: Dana <dana@example.com>\r\nTo: nobody@example.net\r\nSubject: Quarterly figures\r\n"
    b"Date: Mon, 02 Mar 2026 09:00:00 +0000\r\nMIME-Version: 1.0\r\n"
    b"Content-Type: multipart/mixed; boundary=inner\r\n\r\n"
    b"--inner\r\nContent-Type: text/plain\r\n\r\nRETURNED_BODY_TEXT\r\n"
    b"--inner\r\nContent-Type: text/csv\r\nContent-Disposition: attachment; filename=figures.csv\r\n\r\n"
    b"a,b\r\n1,2\r\n--inner--\r\n"
)
_FORWARDED = b"From: Sam <sam@example.com>\r\nSubject: Follow-up\r\n\r\nFORWARDED_BODY_TEXT\r\n"


def _combined(*, report_between: bool = False) -> bytes:
    report = _part("message/delivery-status", _DSN)
    returned = b"Content-Type: message/rfc822\r\n\r\n" + _RETURNED
    forwarded = b"Content-Type: message/rfc822\r\n\r\n" + _FORWARDED
    calendar = b"Content-Type: text/calendar; method=REQUEST\r\n\r\n" + _ICS
    middle = [returned, report, forwarded] if report_between else [report, returned, forwarded]
    return _multipart(_COVER, *middle, calendar, subtype="report; report-type=delivery-status")


@pytest.mark.parametrize("mode", ["latest", "structured"])
@pytest.mark.parametrize("no_calendar_summary", [False, True])
def test_combined_message_keeps_mime_order_attachments_and_calendar_contract(
    tmp_path, mode, no_calendar_summary,
):
    raw = _combined()
    result, diag, front, body = _bundle(
        tmp_path, raw, thread_mode=mode, no_calendar_summary=no_calendar_summary,
    )
    order = [
        body.index("Cover note."),
        body.index("## Delivery report"),
        body.index("## Attached message from Dana dana@example.com"),
        body.index("RETURNED_BODY_TEXT"),
        body.index("## Attached message from Sam sam@example.com"),
        body.index("FORWARDED_BODY_TEXT"),
    ]
    assert order == sorted(order)
    assert body.count("RETURNED_BODY_TEXT") == body.count("FORWARDED_BODY_TEXT") == 1
    assert body.count("Final-Recipient") == 1
    assert "thread_messages" not in front

    written = {path.name: path.read_bytes() for path in result.attachments}
    assert front["attachments"][:4] == [
        "delivery-status.txt", "quarterly-figures.eml", "figures.csv", "follow-up.eml",
    ]
    assert front["attachments"][4].endswith(".ics")
    assert written["delivery-status.txt"] == _DSN
    assert written["quarterly-figures.eml"] == _RETURNED
    assert written["figures.csv"] == b"a,b\r\n1,2"
    assert written["follow-up.eml"] == _FORWARDED
    assert written[front["attachments"][4]] == _ICS
    assert diag["attachments"] == {"referenced": 5, "retained": 5}
    if no_calendar_summary:
        assert "calendar" not in front
    else:
        assert front["calendar"] == ["Planning"]


def test_report_between_attached_messages_renders_between_them(tmp_path):
    parsed = parse_eml_bytes(_combined(report_between=True), source=tmp_path / "parsed.eml")
    assert [r.position for r in parsed.report_parts] == [1]
    assert [m.subject for m in parsed.embedded_messages] == ["Quarterly figures", "Follow-up"]

    body, _, _ = _render(tmp_path, _combined(report_between=True))
    order = [
        body.index("## Attached message from Dana"),
        body.index("## Delivery report"),
        body.index("## Attached message from Sam"),
    ]
    assert order == sorted(order)


def test_digest_children_stay_attached_messages_next_to_a_report(tmp_path):
    first = b"From: One <one@example.com>\r\nSubject: Digest one\r\n\r\nDIGEST_ONE\r\n"
    second = b"From: Two <two@example.com>\r\nSubject: Digest two\r\n\r\nDIGEST_TWO\r\n"
    digest = (
        b'Content-Type: multipart/digest; boundary="d"\r\n\r\n'
        b"--d\r\n\r\n" + first + b"\r\n--d\r\n\r\n" + second + b"\r\n--d--"
    )
    raw = _multipart(_COVER, digest, _part("message/delivery-status", _DSN))
    parsed = parse_eml_bytes(raw, source=tmp_path / "parsed.eml")
    assert [m.subject for m in parsed.embedded_messages] == ["Digest one", "Digest two"]
    assert [r.position for r in parsed.report_parts] == [2]

    body, front, _ = _render(tmp_path, raw)
    assert body.startswith("Cover note.\n\n## Attached message from One")
    order = [body.index("DIGEST_ONE"), body.index("DIGEST_TWO"), body.index("## Delivery report")]
    assert order == sorted(order)
    assert front["attachments"] == ["digest-one.eml", "digest-two.eml", "delivery-status.txt"]


def test_report_inside_an_attached_message_renders_in_that_section(tmp_path):
    bounce = _multipart(
        b"Content-Type: text/plain\r\n\r\nInner bounce note.",
        _part("message/delivery-status", _DSN),
        subtype="report; report-type=delivery-status",
        boundary="bounce",
    )
    raw = _multipart(_COVER, b"Content-Type: message/rfc822\r\n\r\n" + bounce)
    body, _, _ = _render(tmp_path, raw)
    assert body.startswith(
        "Cover note.\n\n## Attached message from Mail Delivery postmaster@example.org"
    )
    order = [body.index("Inner bounce note."), body.index("## Delivery report")]
    assert order == sorted(order)
    assert body.count("## Delivery report") == 1


def test_multi_recipient_report_renders_every_recipient_block(tmp_path):
    payload = _dsn_with(
        b"Reporting-MTA: dns; mx.example.com\r\n",
        b"Final-Recipient: rfc822; first@example.net\r\nAction: failed\r\nStatus: 5.1.1\r\n",
        b"Final-Recipient: rfc822; second@example.net\r\nAction: delayed\r\nStatus: 4.4.7\r\n",
    )
    body, _, _ = _render(tmp_path, _multipart(_COVER, _part("message/delivery-status", payload)))
    (fence,) = _fences(body)
    assert fence.content == (
        "Reporting-MTA: dns; mx.example.com\n\n"
        "Final-Recipient: rfc822; first@example.net\nAction: failed\nStatus: 5.1.1\n\n"
        "Final-Recipient: rfc822; second@example.net\nAction: delayed\nStatus: 4.4.7\n"
    )


# --- returned headers and other message/* parts: attachments only -----------

_PHANTOM = (
    b"Subject: Returned\r\nContent-Type: text/calendar\r\nContent-ID: <phantom@example.com>\r\n\r\n"
    + _ICS + b"\r\nPART_TEXT_MUST_NOT_RENDER\r\n"
)


@pytest.mark.parametrize(
    ("kind", "params", "headers", "name"),
    [
        ("text/rfc822-headers", "", b"", "original-headers.txt"),
        ("message/global-headers", "", b"", "original-headers.txt"),
        ("message/partial", '; id="p@example.com"; number=2; total=3', b"", "message-fragment.txt"),
        (
            "message/partial", '; id="p@example.com"; number=2; total=3',
            b"Content-Disposition: attachment\r\n", "message-fragment.txt",
        ),
        (
            "message/external-body", '; access-type=URL; URL="https://files.example.invalid/report.pdf"',
            b"", "external-body.txt",
        ),
        ("message/x-unknown", "", b"", "message-part.txt"),
    ],
)
@pytest.mark.parametrize("cte", ["7bit", "base64"])
def test_returned_headers_and_other_message_parts_are_attachments_only(
    tmp_path, monkeypatch, kind, params, headers, name, cte,
):
    def no_network(*_args, **_kwargs):
        raise AssertionError("external-body references must never be resolved")

    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setattr(socket.socket, "connect", no_network)

    raw = _multipart(_COVER, _part(kind + params, _PHANTOM, cte=cte, headers=headers))
    parsed = parse_eml_bytes(raw, source=tmp_path / "parsed.eml")
    assert parsed.text_body == "Cover note."
    assert parsed.report_parts == []
    assert parsed.embedded_messages == []
    assert parsed.calendar_parts == []
    assert parsed.inline_cid_to_filename == {}

    result, diag, front, body = _bundle(tmp_path, raw)
    assert body == "Cover note."
    assert front["attachments"] == [name]
    assert "calendar" not in front
    assert [(p.name, p.read_bytes()) for p in result.attachments] == [(name, _PHANTOM)]
    assert diag["attachments"] == {"referenced": 1, "retained": 1}


@pytest.mark.parametrize(
    "ids", [["h1@example.com"], ["h1@example.com", "h2@example.com"], ["h1@example.com", "h1@example.com"]],
)
def test_unnamed_returned_headers_with_content_id_are_listed_once_each(tmp_path, ids):
    # F6: mail-parser lists the unnamed part under its Content-ID and the wire
    # reading lists it as original-headers.txt; they are one attachment. Two
    # distinct parts, even with equal headers, stay two.
    payloads = [f"Subject: Original {i}\r\nFrom: a@example.com\r\n".encode() for i in range(len(ids))]
    if len(set(ids)) == 1 and len(ids) == 2:
        payloads = [payloads[0], payloads[0]]
    parts = [
        f"Content-Type: text/rfc822-headers\r\nContent-ID: <{cid}>\r\n\r\n".encode() + payload
        for cid, payload in zip(ids, payloads, strict=True)
    ]
    raw = _multipart(_COVER, _divergent(b"C D", b"C D", _SECOND, *parts))
    assert "text/rfc822-headers" not in _stdlib_types(raw)

    parsed = parse_eml_bytes(raw, source=tmp_path / "parsed.eml")
    assert parsed.text_body.splitlines() == ["Cover note.", "Second note."]
    assert [(p.filename, p.payload) for p in parsed.attachment_parts] == [
        ("original-headers.txt", payload) for payload in payloads
    ]

    result, diag, front, body = _bundle(tmp_path, raw)
    assert front["attachments"] == ["original-headers.txt"] * len(ids)
    assert [path.read_bytes() for path in result.attachments] == payloads
    assert diag["attachments"] == {"referenced": len(ids), "retained": len(ids)}


def test_identical_unnamed_returned_headers_one_with_cid_keep_both(tmp_path):
    # F6 (g2): two unnamed text/rfc822-headers parts with identical bytes, only
    # one carrying Content-ID, must both survive attachment deduplication.
    payload = b"Subject: Original\r\nFrom: a@example.com\r\n"
    with_cid = b"Content-Type: text/rfc822-headers\r\nContent-ID: <h1@example.com>\r\n\r\n" + payload
    without_cid = b"Content-Type: text/rfc822-headers\r\n\r\n" + payload
    raw = _multipart(_COVER, _divergent(b"C D", b"C D", _SECOND, with_cid, without_cid))
    assert "text/rfc822-headers" not in _stdlib_types(raw)

    parsed = parse_eml_bytes(raw, source=tmp_path / "parsed.eml")
    assert [(p.filename, p.payload) for p in parsed.attachment_parts] == [
        ("original-headers.txt", payload),
        ("original-headers.txt", payload),
    ]
    result, diag, front, _ = _bundle(tmp_path, raw)
    assert front["attachments"] == ["original-headers.txt", "original-headers.txt"]
    assert [(p.name, p.read_bytes()) for p in result.attachments] == [
        ("original-headers.txt", payload),
        ("original-headers-2.txt", payload),
    ]
    assert diag["attachments"] == {"referenced": 2, "retained": 2}


def test_declared_filename_wins_and_names_repeat_with_bundle_collision_suffix(tmp_path):
    raw = _multipart(
        _COVER,
        _part("message/delivery-status", _DSN, headers=b'Content-Disposition: attachment; filename="bounce.txt"\r\n'),
        _part("message/delivery-status", _DSN),
        _part("message/delivery-status", _DSN),
        _part("text/rfc822-headers", b"Subject: Original\r\n"),
    )
    result, _, front, body = _bundle(tmp_path, raw)
    assert front["attachments"] == [
        "bounce.txt", "delivery-status.txt", "delivery-status.txt", "original-headers.txt",
    ]
    assert [p.name for p in result.attachments] == [
        "bounce.txt", "delivery-status.txt", "delivery-status-2.txt", "original-headers.txt",
    ]
    assert body.count("## Delivery report") == 3


# --- escaping, sanitization and bounds ----------------------------------------


def test_hostile_values_stay_inside_a_longer_fence(tmp_path):
    ticks = "`" * 10
    payload = (
        b"Reporting-MTA: dns; [click](https://evil.example/) **bold** _em_ <https://evil.example/>\r\n"
        b"X-Html: <img src=x onerror=alert(1)><script>alert(2)</script>&amp;\r\n"
        b"X-Ticks: before " + ticks.encode() + b" after\r\n"
        b"X-Folded: first\r\n"
        b" ```\r\n"
        b"\t~~~\r\n"
        b"X-Control: a\x00b\x01c\x07d\x1be\x7ff\x0cg\th\xc2\x85i\xe2\x80\xa8j\r\n"
        b"# Not-A-Heading: value\r\n"
        b"not a field line\r\n"
        b" orphan continuation\r\n"
        b"\r\n"
        b"Final-Recipient: rfc822; nobody@example.net\r\n"
    )
    body, _, _ = _render(tmp_path, _multipart(_COVER, _part("message/delivery-status", payload, cte="8bit")))

    tokens = _MARKDOWN.parse(body)
    kinds = {token.type for token in tokens} | {
        child.type for token in tokens for child in (token.children or ())
    }
    assert not kinds & {"link_open", "html_inline", "html_block", "strong_open", "em_open", "image"}
    (fence,) = _fences(body)
    assert fence.markup == "`" * 11
    assert fence.info == "text"
    assert fence.content.splitlines() == [
        "Reporting-MTA: dns; [click](https://evil.example/) **bold** _em_ <https://evil.example/>",
        "X-Html: <img src=x onerror=alert(1)><script>alert(2)</script>&amp;",
        f"X-Ticks: before {ticks} after",
        "X-Folded: first ``` ~~~",
        # Controls are removed; tab and U+2028 are whitespace and collapse to one space.
        "X-Control: abcdefg hi j",
        "",
        "Final-Recipient: rfc822; nobody@example.net",
    ]
    assert body.endswith("`" * 11)


def test_field_names_and_values_are_truncated(tmp_path):
    long_name = "X-" + "N" * 150
    payload = (
        b"X-Long: " + b"v" * 10_000 + b"\r\n"
        + long_name.encode() + b": short\r\n"
    )
    body, _, _ = _render(tmp_path, _multipart(_COVER, _part("message/delivery-status", payload)))
    (fence,) = _fences(body)
    value_line, name_line = fence.content.splitlines()
    assert value_line == "X-Long: " + "v" * MAX_REPORT_FIELD_VALUE
    assert name_line == long_name[:MAX_REPORT_FIELD_NAME] + ": short"
    assert "Report truncated" not in body


def _peak_render_bytes(payload: bytes) -> tuple[str | None, int]:
    # A child owns the tracer. tracemalloc counts every thread, so in a
    # pytest-xdist worker a scheduling message that arrives during the
    # measurement would be counted as rendering.
    script = textwrap.dedent("""
        import json, sys, tracemalloc
        from dead_letter.core.render import ReportBudget, render_report_section
        from dead_letter.core.types import ReportPart

        tracemalloc.stop()
        part = ReportPart("message/delivery-status", "delivery-status.txt", sys.stdin.buffer.read())
        tracemalloc.start()
        section = render_report_section(part, ReportBudget())
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        print(json.dumps([section, peak]))
    """)
    child = subprocess.run([sys.executable, "-c", script], input=payload, capture_output=True, check=True, timeout=60)
    section, peak = json.loads(child.stdout)
    return section, peak


def test_report_parsing_reads_values_only_as_far_as_they_render():
    # F9: a 1 MB value, a field folded over thousands of lines and thousands
    # of omitted blocks are read in bounded memory, not decoded whole.
    long_value = b"X-Long: " + b"v" * 1_000_000 + b"\r\n"
    folded = b"X-Folded: start\r\n" + b" more\r\n" * 50_000
    many = b"\r\n" + b"".join(f"\r\nFinal-Recipient: rfc822; r{i}@example.net\r\n".encode() for i in range(20_000))
    payload = long_value + folded + many
    assert len(payload) > 1_500_000

    section, peak = _peak_render_bytes(payload)
    assert section is not None
    assert peak < 256 * 1024
    (fence,) = _fences(section)
    lines = fence.content.splitlines()
    assert lines[0] == "X-Long: " + "v" * MAX_REPORT_FIELD_VALUE
    assert lines[1] == "X-Folded: start" + " more" * ((MAX_REPORT_FIELD_VALUE - len("start")) // len(" more"))
    assert len(fence.content.rstrip("\n").split("\n\n")) == MAX_REPORT_BLOCKS
    assert section.endswith(
        f"Report truncated: {20_000 - MAX_REPORT_BLOCKS + 1} blocks omitted. "
        "The attachment `delivery-status.txt` holds the complete report."
    )


def test_streamed_values_keep_utf8_tag_runs_and_whitespace_across_chunks(tmp_path):
    # Values are decoded a few KiB at a time. A Tag run, a whitespace run and
    # multi-byte characters that cross those chunk boundaries render as if the
    # value was read whole, and the Tag run is counted once.
    hidden = "\U000e0049" * 1500  # 6000 bytes, split mid-character by the first chunk
    value = f" a{hidden}b{' ' * 6000}c{'é' * 3000}".encode()
    payload = b"X-Mixed:" + value + b"\r\n\tfolded\r\nX-Fold: one\r\n \t two\r\n"
    raw = _multipart(_COVER, _part("message/delivery-status", payload, cte="8bit"))
    body, _, diagnostics = _render(tmp_path, raw)
    (fence,) = _fences(body)
    assert fence.content.splitlines() == [
        "X-Mixed: ab c" + "é" * (MAX_REPORT_FIELD_VALUE - len("ab c")),
        "X-Fold: one two",
    ]
    assert diagnostics["stripped_hidden_text"] == {"count": 1, "reasons": [REASON_UNICODE_TAG]}


def test_block_limit_stops_with_a_note_naming_the_attachment(tmp_path):
    payload = _dsn_with(*(f"Final-Recipient: rfc822; r{i}@example.net\r\n".encode() for i in range(150)))
    body, front, _ = _render(tmp_path, _multipart(_COVER, _part("message/delivery-status", payload)))
    (fence,) = _fences(body)
    blocks = fence.content.rstrip("\n").split("\n\n")
    assert len(blocks) == MAX_REPORT_BLOCKS
    assert blocks[-1] == "Final-Recipient: rfc822; r99@example.net"
    assert body.endswith(
        "```\n\nReport truncated: 50 blocks omitted. "
        "The attachment `delivery-status.txt` holds the complete report."
    )
    assert front["attachments"] == ["delivery-status.txt"]


@pytest.mark.parametrize(("fields", "omitted"), [(51, "1 field"), (500, "450 fields")])
def test_field_limit_is_per_block_and_later_recipient_blocks_still_render(tmp_path, fields, omitted):
    # F7: a noisy per-message block is cut at the field limit; the recipient
    # blocks after it still render, and the note counts what was left out.
    payload = b"".join(f"X-Field-{i}: value {i}\r\n".encode() for i in range(fields))
    payload += b"\r\nFinal-Recipient: rfc822; later@example.net\r\nAction: failed\r\n"
    payload += b"\r\nFinal-Recipient: rfc822; last@example.net\r\n"
    raw = _multipart(_COVER, _part("message/delivery-status", payload))
    result, _, _, body = _bundle(tmp_path, raw)
    (fence,) = _fences(body)
    assert fence.content.splitlines() == [
        *(f"X-Field-{i}: value {i}" for i in range(MAX_REPORT_FIELDS_PER_BLOCK)),
        "",
        "Final-Recipient: rfc822; later@example.net",
        "Action: failed",
        "",
        "Final-Recipient: rfc822; last@example.net",
    ]
    assert body.endswith(
        f"Report truncated: {omitted} omitted. "
        "The attachment `delivery-status.txt` holds the complete report."
    )
    assert [p.read_bytes() for p in result.attachments] == [payload]


def test_field_and_block_limits_are_counted_together(tmp_path):
    blocks = [b"".join(f"X-Field-{i}: v\r\n".encode() for i in range(52))]
    blocks += [f"Final-Recipient: rfc822; r{i}@example.net\r\n".encode() for i in range(MAX_REPORT_BLOCKS + 2)]
    payload = _dsn_with(*blocks)
    body, _, _ = _render(tmp_path, _multipart(_COVER, _part("message/delivery-status", payload)))
    (fence,) = _fences(body)
    assert len(fence.content.rstrip("\n").split("\n\n")) == MAX_REPORT_BLOCKS
    assert body.endswith(
        "Report truncated: 2 fields and 3 blocks omitted. "
        "The attachment `delivery-status.txt` holds the complete report."
    )


_HOSTILE_NAMES = [
    "[click](https://evil.example)",
    "_sample_.txt",
    "*em* and **strong**.txt",
    "__strong__.txt",
    "![img](https://evil.example/x.png)",
    "<img src=x onerror=alert(1)>.txt",
    "<https://evil.example>",
    "bounce&amp;&lt;1&gt;.txt",
    "`tick`.txt",
    "a``b```c.txt",
    " spaced name ",
    "\\[not escaped\\].txt",
]


@pytest.mark.parametrize("name", _HOSTILE_NAMES)
def test_note_names_the_attachment_as_a_literal_code_span(name):
    # F3: the sender chooses the file name; in the note it is never a link,
    # image, emphasis or HTML, and it reads back exactly.
    payload = _truncated_dsn("nobody@example.net")
    (section,) = render_report_sections([ReportPart("message/delivery-status", name, payload)])
    assert section is not None
    note = section.rpartition("\n\n")[2]
    assert note.startswith("Report truncated: 10 fields omitted. The attachment ")
    assert not _inline_types(note) & _ACTIVE_MARKDOWN
    (paragraph,) = [token for token in _MARKDOWN.parse(note) if token.type == "inline"]
    spans = [child for child in paragraph.children if child.type == "code_inline"]
    assert [span.content for span in spans] == [name]
    texts = [child.content for child in paragraph.children if child.type == "text"]
    assert texts == ["Report truncated: 10 fields omitted. The attachment ", " holds the complete report."]


def test_declared_hostile_filename_stays_inert_in_the_converted_note(tmp_path):
    # The sanitizer keeps the last path segment, so the target has no slash.
    filename = "[click](https:evil.example) _sample_ **b** `x`.txt"
    headers = f'Content-Disposition: attachment; filename="{filename}"\r\n'.encode()
    raw = _multipart(_COVER, _part("message/delivery-status", _truncated_dsn("a@example.net"), headers=headers))
    result, _, front, body = _bundle(tmp_path, raw)
    (written,) = front["attachments"]
    assert written == "[click](https_evil.example) _sample_ __b__ `x`.txt"
    assert [path.name for path in result.attachments] == [written]
    assert not _inline_types(body) & _ACTIVE_MARKDOWN
    assert body.endswith(f"The attachment ``{written}`` holds the complete report.")


# --- truncation notes name the file the bundle writes ------------------------


def test_duplicate_truncated_reports_name_their_own_bundle_files(tmp_path):
    # F4: two unnamed reports are both listed as delivery-status.txt; the
    # bundle writes the second as delivery-status-2.txt and its note says so.
    first, second = _truncated_dsn("first@example.net"), _truncated_dsn("second@example.net")
    raw = _multipart(_COVER, _part("message/delivery-status", first), _part("message/delivery-status", second))
    result, _, front, body = _bundle(tmp_path, raw)
    assert front["attachments"] == ["delivery-status.txt", "delivery-status.txt"]
    assert [(path.name, path.read_bytes()) for path in result.attachments] == [
        ("delivery-status.txt", first), ("delivery-status-2.txt", second),
    ]
    notes = re.findall(r"The attachment `([^`]+)` holds the complete report\.", body)
    assert notes == ["delivery-status.txt", "delivery-status-2.txt"]
    order = [body.index("first@example.net"), body.index("second@example.net")]
    assert order == sorted(order)


def test_reports_match_their_file_by_content_and_skip_colliding_names(tmp_path):
    # F4: a declared name that takes the default name first pushes the report
    # to the suffixed file; identical reports still get distinct files.
    same = _truncated_dsn("same@example.net")
    named = b'Content-Disposition: attachment; filename="delivery-status.txt"\r\n'
    raw = _multipart(
        _COVER,
        _part("text/plain", b"not a report", headers=named),
        _part("message/delivery-status", same),
        _part("message/delivery-status", same),
    )
    result, _, _, body = _bundle(tmp_path, raw)
    assert [path.name for path in result.attachments] == [
        "delivery-status.txt", "delivery-status-2.txt", "delivery-status-3.txt",
    ]
    assert re.findall(r"The attachment `([^`]+)` holds", body) == ["delivery-status-2.txt", "delivery-status-3.txt"]


def test_case_only_filename_collision_updates_planned_and_bundle_names(tmp_path):
    # F4 (g2): on case-insensitive filesystems, case-only collisions reserve a
    # suffixed name so truncation notes match the actual bundle filename.
    assert _planned_attachment_names(["mime.py", "MIME.py"], case_insensitive=True) == [
        "mime.py",
        "MIME-2.py",
    ]
    assert _planned_attachment_names(["mime.py", "MIME.py"], case_insensitive=False) == [
        "mime.py",
        "MIME.py",
    ]

    named = b'Content-Disposition: attachment; filename="DELIVERY-STATUS.TXT"\r\n'
    raw = _multipart(
        _COVER,
        _part("text/plain", b"not a report", headers=named),
        _part("message/delivery-status", _truncated_dsn("case@example.net")),
    )
    result, _, _, body = _bundle(tmp_path, raw)
    actual_report_file = result.attachments[1].name
    assert re.findall(r"The attachment `([^`]+)` holds", body) == [actual_report_file]


def _bounce(*reports: bytes, subject: str = "Undeliverable") -> bytes:
    return _multipart(
        b"Content-Type: text/plain\r\n\r\nInner bounce note.", *reports, boundary="bounce",
    ).replace(b"Subject: Undeliverable", f"Subject: {subject}".encode(), 1)


def test_nested_truncated_report_names_the_enclosing_attached_message(tmp_path):
    # F4: the inner report's own attachment is not written to the bundle,
    # only the attached message holding it; each note names that file.
    inner = _part("message/delivery-status", _truncated_dsn("inner@example.net"))
    returned = _bounce(inner, subject="Quarterly figures")
    raw = _multipart(_COVER, _forward(returned), _forward(returned))
    result, _, front, body = _bundle(tmp_path, raw)
    assert front["attachments"] == ["quarterly-figures.eml", "quarterly-figures.eml"]
    assert [(path.name, path.read_bytes()) for path in result.attachments] == [
        ("quarterly-figures.eml", returned), ("quarterly-figures-2.eml", returned),
    ]
    assert body.count("## Delivery report") == 2
    assert re.findall(r"The attachment `([^`]+)` holds", body) == ["quarterly-figures.eml", "quarterly-figures-2.eml"]
    assert "delivery-status.txt" not in body

    # Without a bundle nothing is written; notes name the attachment as listed.
    eml = tmp_path / "nested.eml"
    eml.write_bytes(raw)
    single = convert(eml, output=tmp_path / "single.md")
    assert single.success, single.error
    flat = single.output.read_text(encoding="utf-8")
    assert re.findall(r"The attachment `([^`]+)` holds", flat) == ["quarterly-figures.eml", "quarterly-figures.eml"]


def test_doubly_nested_report_names_the_outermost_attached_message(tmp_path):
    inner = _bounce(_part("message/delivery-status", _truncated_dsn("deep@example.net")), subject="Deepest")
    middle = _multipart(_SECOND, _forward(inner), boundary="middle").replace(
        b"Subject: Undeliverable", b"Subject: Middle", 1,
    )
    result, _, _, body = _bundle(tmp_path, _multipart(_COVER, _forward(middle)))
    assert [path.name for path in result.attachments] == ["middle.eml"]
    assert re.findall(r"The attachment `([^`]+)` holds", body) == ["middle.eml"]


# --- one budget for the whole document -----------------------------------------


def _recipient_reports(prefix: str, count: int) -> list[bytes]:
    return [
        _part("message/delivery-status", f"Final-Recipient: rfc822; {prefix}{i}@example.net\r\n".encode())
        for i in range(count)
    ]


@pytest.mark.parametrize("outer_first", [True, False])
def test_section_limit_spans_attached_messages_in_mime_order(tmp_path, outer_first):
    # F5: six outer and six inner reports render ten sections in all, the
    # first ten in the order they appear.
    attached = _forward(_bounce(*_recipient_reports("inner", 6)))
    outer = _recipient_reports("outer", 6)
    raw = _multipart(_COVER, *outer, attached) if outer_first else _multipart(_COVER, attached, *outer)
    body, front, _ = _render(tmp_path, raw)
    assert body.count("## Delivery report") == MAX_REPORT_SECTIONS
    shown = re.findall(r"Final-Recipient: rfc822; (\w+?\d)@example\.net", body)
    first, second = ("outer", "inner") if outer_first else ("inner", "outer")
    assert shown == [f"{first}{i}" for i in range(6)] + [f"{second}{i}" for i in range(4)]
    assert len(front["attachments"]) == 7


def test_report_text_budget_spans_attached_messages(tmp_path):
    # F5: report text of the outer message and an attached message together
    # stays within one 64 KiB budget.
    block = b"Diagnostic-Code: smtp; " + b"x" * 900 + b"\r\n"
    big = _dsn_with(*([block] * 12))  # about 11 KB of section text each
    reports = [_part("message/delivery-status", big) for _ in range(4)]
    raw = _multipart(_COVER, *reports, _forward(_bounce(*reports)))
    body, _, _ = _render(tmp_path, raw)
    # Four outer sections fit; the attached message's reports get what is left.
    outer, _, attached = body.partition("## Attached message from")
    assert outer.count("## Delivery report") == 4
    assert "Report truncated" not in outer
    assert 0 < attached.count("## Delivery report") < 4
    assert _report_text_bytes(body) <= MAX_REPORT_TEXT_BYTES < 8 * len(big)
    assert body.count("Report truncated at the 64 KiB limit for report text") == 1
    assert body.endswith("blocks omitted. The attachment `undeliverable.eml` holds the complete report.")


def test_at_most_ten_report_sections_per_message(tmp_path):
    reports = [
        _part("message/delivery-status", f"Final-Recipient: rfc822; r{i}@example.net\r\n".encode())
        for i in range(12)
    ]
    body, front, _ = _render(tmp_path, _multipart(_COVER, *reports))
    assert body.count("## Delivery report") == MAX_REPORT_SECTIONS
    assert "r9@example.net" in body
    assert "r10@example.net" not in body
    assert len(front["attachments"]) == 12


def test_report_text_budget_stops_cleanly_with_a_note(tmp_path):
    block = b"Diagnostic-Code: smtp; " + b"x" * 900 + b"\r\n"
    payload = _dsn_with(*([block] * 8))  # about 7.4 KB of section text each
    parts = [ReportPart("message/delivery-status", "delivery-status.txt", payload) for _ in range(10)]
    sections = render_report_sections(parts)
    rendered = [section for section in sections if section is not None]
    assert 1 < len(rendered) < len(parts)
    assert sum(len(section.encode("utf-8")) + 2 for section in rendered) <= MAX_REPORT_TEXT_BYTES
    *complete, last = rendered
    assert all("Report truncated" not in section for section in complete)
    assert last.endswith(
        "blocks omitted. The attachment `delivery-status.txt` holds the complete report."
    )
    assert "Report truncated at the 64 KiB limit for report text: " in last
    assert last.partition("\n\n")[2].partition("\n\nReport truncated")[0].endswith("```")
    assert sections[len(rendered):] == [None] * (len(parts) - len(rendered))

    raw = _multipart(_COVER, *(_part("message/delivery-status", payload) for _ in range(10)))
    body, _, _ = _render(tmp_path, raw)
    assert body.count("## Delivery report") == len(rendered)
    assert "Report truncated at the 64 KiB limit for report text" in body


@pytest.mark.parametrize(
    "payload",
    [b"", b"\x00\xff\xfe\x89PNG\r\n\x1a\n\x00\x00binary", "Final-Recipient: x".encode("utf-16"), b"no fields here\r\n"],
)
def test_report_without_fields_is_an_attachment_only(tmp_path, payload):
    raw = _multipart(_COVER, _part("message/delivery-status", payload, cte="base64"))
    result, _, front, body = _bundle(tmp_path, raw)
    assert body == "Cover note."
    assert front["attachments"] == ["delivery-status.txt"]
    assert [p.read_bytes() for p in result.attachments] == [payload]


def test_unicode_tags_follow_strip_hidden_text(tmp_path):
    hidden = "\U000e0049\U000e0047\U000e004e"
    payload = f"Diagnostic-Code: smtp; 550{hidden} unknown\r\n".encode()
    raw = _multipart(_COVER, _part("message/delivery-status", payload, cte="8bit"))

    body, _, diagnostics = _render(tmp_path, raw)
    (fence,) = _fences(body)
    assert fence.content == "Diagnostic-Code: smtp; 550 unknown\n"
    assert diagnostics is not None
    assert diagnostics["stripped_hidden_text"] == {"count": 1, "reasons": [REASON_UNICODE_TAG]}

    kept, _, kept_diagnostics = _render(tmp_path, raw, strip_hidden_text=False)
    (fence,) = _fences(kept)
    assert fence.content == f"Diagnostic-Code: smtp; 550{hidden} unknown\n"
    assert "stripped_hidden_text" not in (kept_diagnostics or {})


def test_invisible_unicode_carriers_follow_strip_hidden_text(tmp_path):
    # Zero-width run, bidi override and an unsanctioned variation selector (#389).
    hidden = "\u200b\u200b\u2060\u202e\ufe01"
    payload = f"Diagnostic-Code: smtp; 550{hidden} unknown user\r\n".encode()
    raw = _multipart(_COVER, _part("message/delivery-status", payload, cte="8bit"))

    body, _, diagnostics = _render(tmp_path, raw)
    (fence,) = _fences(body)
    assert fence.content == "Diagnostic-Code: smtp; 550 unknown user\n"
    assert diagnostics is not None
    assert diagnostics["stripped_hidden_text"]["count"] >= 1

    kept, _, kept_diagnostics = _render(tmp_path, raw, strip_hidden_text=False)
    (fence,) = _fences(kept)
    assert fence.content == f"Diagnostic-Code: smtp; 550{hidden} unknown user\n"
    assert "stripped_hidden_text" not in (kept_diagnostics or {})


def test_attached_message_header_gets_the_unicode_pass(tmp_path):
    inner = (
        b"From: Ali\xc2\xadce <alice@example.org>\r\nSubject: Hel\xe2\x80\x8b\xe2\x80\x8blo\r\n"
        b"Date: Mon, 2 Mar 2026 10:00:00 +0000\r\nMIME-Version: 1.0\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nInner text.\r\n"
    )
    raw = _multipart(_COVER, _part("message/rfc822", inner, cte="8bit"))
    body, _, _ = _render(tmp_path, raw)
    (heading,) = [line for line in body.splitlines() if line.startswith("## Attached message")]
    assert "\u00ad" not in heading and "\u200b" not in heading
    assert "Hello" in heading


# --- every output path places report sections alike --------------------------


@pytest.mark.parametrize("mode", [ThreadMode.LATEST, ThreadMode.STRUCTURED])
def test_convert_bundle_and_mbox_import_render_report_sections_alike(tmp_path, mode):
    raw = _combined()
    options = ConvertOptions(thread_mode=mode)
    eml = tmp_path / "bounce.eml"
    eml.write_bytes(raw)
    single = convert(eml, output=tmp_path / "single.md", options=options)
    assert single.success, single.error
    _, _, bundle_front, bundle_body = _bundle(tmp_path, raw, thread_mode=mode)

    archive = tmp_path / "bounces.mbox"
    archive.write_bytes(b"From postmaster@example.org Mon Mar  2 10:00:00 2026\n" + raw)
    [flat] = list(convert_mbox(archive, output=tmp_path / "flat", options=options))
    [bundled] = list(convert_mbox(archive, output=tmp_path / "cabinet", options=options, bundles=True))
    assert flat.success and bundled.success

    def body_of(path: Path) -> str:
        return path.read_text(encoding="utf-8").split("---\n", 2)[2].strip()

    expected = body_of(single.output)
    assert "## Delivery report" in expected
    assert body_of(flat.output) == body_of(bundled.output) == bundle_body == expected
    assert "thread_messages" not in bundle_front


def test_report_text_is_not_in_pipeline_zones(tmp_path):
    source = tmp_path / "bounce.eml"
    source.write_bytes(_combined())
    *_, threaded = _build_pipeline_snapshot(
        source, ConvertOptions(dry_run=True, thread_mode=ThreadMode.STRUCTURED)
    )
    text = "\n".join(zone.content for zone in threaded.zones)
    assert "Cover note." in text
    assert "Final-Recipient" not in text
    assert "Reporting-MTA" not in text
    assert "Delivery report" not in text


def test_report_limits_match_the_documented_contract():
    # docs/reference/contracts-core.md restates these numbers; change both together.
    assert (
        MAX_REPORT_SECTIONS,
        MAX_REPORT_TEXT_BYTES,
        MAX_REPORT_BLOCKS,
        MAX_REPORT_FIELDS_PER_BLOCK,
        MAX_REPORT_FIELD_NAME,
        MAX_REPORT_FIELD_VALUE,
    ) == (10, 64 * 1024, 100, 50, 100, 1_000)
    contract = (Path(__file__).resolve().parents[2] / "docs/reference/contracts-core.md").read_text(encoding="utf-8")
    assert (
        "at most 10 sections, 64 KiB of report text total, 100 blocks per report, 50 fields per block, "
        "100-character field names and 1,000-character values"
    ) in contract
