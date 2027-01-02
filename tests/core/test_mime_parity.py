"""The stdlib reading of a clean message is mail-parser's reading of it, field by field.

Every message here is parsed twice from the same bytes: with the fast path of
``mime.py`` and without it. ``_is_clean_stdlib_eligible`` decides which messages
take it, so these tests also pin what must never be eligible.
"""

from __future__ import annotations

import base64
import dataclasses
from collections.abc import Iterator
from contextlib import contextmanager
from email.message import EmailMessage
from email.parser import BytesParser
from email.policy import SMTP
from pathlib import Path
from typing import Any

import mailparser
import pytest
from hypothesis import example, given, settings, strategies as st
from mailparser.dates import parse_mail_date
from mailparser.utils import decode_header_part, get_addresses

from dead_letter.core import mbox_import, mime
from dead_letter.core._mime_security import inspect_security
from dead_letter.core._pipeline import convert_bytes
from dead_letter.core.charset_labels import MAIL_POLICY
from dead_letter.core.types import ConvertOptions, ParsedEmail

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES = sorted({
    *(REPO_ROOT / "benchmarks").rglob("*.eml"),
    *(REPO_ROOT / "docs" / "recipes").rglob("*.eml"),
    *(REPO_ROOT / "tests").rglob("*.eml"),
})


# --------------------------------------------------------------------------
# Harness
# --------------------------------------------------------------------------


@contextmanager
def _fast_path(enabled: bool) -> Iterator[None]:
    before = mime._STDLIB_FAST_PATH_ENABLED
    mime._STDLIB_FAST_PATH_ENABLED = enabled
    try:
        yield
    finally:
        mime._STDLIB_FAST_PATH_ENABLED = before


def _plain(value: Any) -> Any:
    """``value`` as plain data, with every dataclass field, also those left out of ``==`` and ``repr``."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            "type": type(value).__name__,
            **{field.name: _plain(getattr(value, field.name)) for field in dataclasses.fields(value)},
        }
    if isinstance(value, dict):
        # Pairs, as the order of headers and attachments shows in the output.
        return [(key, _plain(item)) for key, item in value.items()]
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _parsed(raw: bytes, *, fast: bool, payloads: bool) -> dict[str, Any]:
    with _fast_path(fast):
        try:
            parsed = mime.parse_eml_bytes(
                raw, source="message.eml", include_attachment_payloads=payloads, include_header_metadata=True,
            )
        except Exception as exc:
            return {"error": (type(exc).__name__, str(exc))}
    return _plain(parsed)


def _converted(raw: bytes, *, fast: bool) -> dict[str, Any]:
    with _fast_path(fast):
        output = convert_bytes(
            raw, options=ConvertOptions(include_all_headers=True), include_attachment_payloads=True,
        )
    return _plain(output)


def _eligible(raw: bytes) -> bool:
    message = mime._parsed_message(raw)
    security = inspect_security(
        raw, message, parse=mime._parsed_message, declared_filename=mime._declared_filename,
        parse_lenient=mime._leniently_parsed_message, max_depth=mime.MAX_EMBEDDED_MESSAGE_DEPTH,
    )
    return mime._is_clean_stdlib_eligible(message, security)


def _assert_parity(raw: bytes) -> bool:
    """Both readings of ``raw`` are equal; whether the fast path read it."""
    for payloads in (False, True):
        with_mailparser = _parsed(raw, fast=False, payloads=payloads)
        fast = _parsed(raw, fast=True, payloads=payloads)
        assert fast.keys() == with_mailparser.keys()
        for name in with_mailparser:
            assert fast[name] == with_mailparser[name], f"{name} (payloads={payloads})"
    assert _converted(raw, fast=True) == _converted(raw, fast=False)
    return _eligible(raw)


@pytest.fixture
def mailparser_reads(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    """The bytes mail-parser was asked to read."""
    reads: list[bytes] = []
    read = mime.read_with_mailparser

    def counting(raw: bytes, message: Any) -> mailparser.MailParser:
        reads.append(raw)
        return read(raw, message)

    monkeypatch.setattr(mime, "read_with_mailparser", counting)
    monkeypatch.setattr(mbox_import, "read_with_mailparser", counting)
    return reads


def test_the_snapshot_holds_every_field() -> None:
    snapshot = _parsed(b"Subject: x\n\nbody\n", fast=True, payloads=True)
    assert snapshot.keys() == {"type", *(field.name for field in dataclasses.fields(ParsedEmail))}
    assert {"_tnef_occurrences", "security_outline", "raw_header_metadata", "defects"} <= snapshot.keys()


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------


@pytest.mark.parametrize("path", FIXTURES, ids=lambda path: path.relative_to(REPO_ROOT).as_posix())
def test_fixture_parity(path: Path) -> None:
    _assert_parity(path.read_bytes())


def test_most_fixtures_take_the_fast_path(mailparser_reads: list[bytes]) -> None:
    eligible = []
    for path in FIXTURES:
        raw = path.read_bytes()
        mailparser_reads.clear()
        mime.parse_eml_bytes(raw, source=path, include_attachment_payloads=False)
        # The predicate is what decides: mail-parser reads exactly the other ones.
        assert (raw not in mailparser_reads) is _eligible(raw), path
        if _eligible(raw):
            eligible.append(path)
    assert len(FIXTURES) >= 190
    assert len(eligible) / len(FIXTURES) > 0.9


# --------------------------------------------------------------------------
# A clean message, and every change that must send it to mail-parser
# --------------------------------------------------------------------------

PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + bytes(range(64)))
CLEAN = b"\n".join([
    b"Received: from a.example.com (a.example.com [192.0.2.1]) by b.example.com with ESMTPS id x1"
    b" for <bob@example.com>; Mon, 03 Aug 2026 09:00:01 +0000",
    b"From: Alice Example <alice@example.com>",
    b'To: "Bob, B." <bob@example.com>, carol@example.com',
    b"Subject: =?utf-8?q?Caf=C3=A9?= plans",
    b"Date: Mon, 03 Aug 2026 11:00:00 +0200",
    b"Message-ID: <one@example.com>",
    b"MIME-Version: 1.0",
    b'Content-Type: multipart/mixed; boundary="outer"',
    b"",
    b"--outer",
    b'Content-Type: multipart/alternative; boundary="inner"',
    b"",
    b"--inner",
    b"Content-Type: text/plain; charset=utf-8",
    b"Content-Transfer-Encoding: 8bit",
    b"",
    "Plain café".encode(),
    b"--inner",
    b"Content-Type: text/html; charset=utf-8",
    b"Content-Transfer-Encoding: quoted-printable",
    b"",
    b'<p>HTML caf=C3=A9 <img src=3D"cid:logo@example.com"></p>',
    b"--inner--",
    b"",
    b"--outer",
    b"Content-Type: image/png",
    b'Content-Disposition: inline; filename="logo.png"',
    b"Content-ID: <logo@example.com>",
    b"Content-Transfer-Encoding: base64",
    b"",
    PNG,
    b"--outer",
    b"Content-Type: application/pdf",
    b'Content-Disposition: attachment; filename="report.pdf"',
    b"",
    b"%PDF",
    b"--outer--",
    b"",
])


def test_the_clean_message_is_read_without_mail_parser(mailparser_reads: list[bytes]) -> None:
    assert _assert_parity(CLEAN)
    mailparser_reads.clear()
    parsed = mime.parse_eml_bytes(CLEAN, source="m.eml")
    assert mailparser_reads == []
    assert (parsed.sender, parsed.date) == ("alice@example.com", "2026-08-03T09:00:00+00:00")
    assert parsed.subject == "Café plans"
    assert parsed.headers["To"] == "Bob, B. bob@example.com, carol@example.com"
    assert parsed.text_body.strip() == "Plain café"
    assert parsed.html_body is not None and "HTML café" in parsed.html_body
    assert [(part.filename, part.payload) for part in parsed.attachment_parts] == [
        ("logo.png", base64.b64decode(PNG)), ("report.pdf", b"%PDF"),
    ]
    assert parsed.defects == []


PDF_TYPE = b"Content-Type: application/pdf"
PDF_NAME = b'attachment; filename="report.pdf"'
PLAIN_TYPE = b"Content-Type: text/plain; charset=utf-8"
PLAIN_ENCODING = b"Content-Transfer-Encoding: 8bit"
OUTER_TYPE = b'Content-Type: multipart/mixed; boundary="outer"'
FROM = b"From: Alice Example <alice@example.com>"
DATE = b"Date: Mon, 03 Aug 2026 11:00:00 +0200"

NOT_CLEAN: dict[str, tuple[bytes, bytes]] = {
    # Defects of the email package.
    "missing close delimiter": (b"--outer--\n", b""),
    "no start boundary": (b'boundary="outer"', b'boundary="other"'),
    "no boundary": (b'; boundary="outer"', b""),
    "header without a colon": (b"MIME-Version: 1.0\n", b"MIME-Version: 1.0\nnot a header\n"),
    "invalid base64 in a body": (
        PLAIN_ENCODING + b"\n\n" + "Plain café".encode(), b"Content-Transfer-Encoding: base64\n\nQUJD*RA=",
    ),
    "encoded multipart": (OUTER_TYPE, OUTER_TYPE + b"\nContent-Transfer-Encoding: base64"),
    # Comments: GHSA-8fcv-4xh6-pph7 and GHSA-q694-pvcf-885p.
    "comment in Content-Type": (b"Content-Type: text/html;", b"Content-Type: (x) text/html;"),
    "comment after Content-Type": (b"Content-Type: text/html; charset=utf-8", b"Content-Type: text/html (x); charset=utf-8"),
    "comment after quoted parameter": (PDF_TYPE, PDF_TYPE + b'; name="report.pdf" (x)'),
    "comment in Content-Transfer-Encoding": (b"Encoding: base64", b"Encoding: base64 (x)"),
    "comment before Content-Transfer-Encoding": (b"Encoding: base64", b"Encoding: (x) base64"),
    # Repeated fields.
    "two Content-Type": (PLAIN_TYPE, PLAIN_TYPE + b"\nContent-Type: text/html"),
    "two Content-Transfer-Encoding": (b"Encoding: base64", b"Encoding: base64\nContent-Transfer-Encoding: 7bit"),
    "two Content-Disposition": (PDF_NAME, PDF_NAME + b"\nContent-Disposition: inline"),
    "two Content-ID": (b"Content-ID: <logo", b"Content-ID: <first@example.com>\nContent-ID: <logo"),
    # Transfer encodings.
    "unknown encoding": (b"Encoding: base64", b"Encoding: x-base64"),
    "uuencode": (b"Encoding: base64", b"Encoding: x-uuencode"),
    "empty encoding": (b"Encoding: base64", b"Encoding:"),
    "encoding with trailing space": (b"Encoding: base64", b"Encoding: base64 "),
    "uuencoded block in a text": (b"Plain caf", b"begin 644 a.txt\n#0V%T\n`\nend\nPlain caf"),
    "uuencoded block after bare CR": (b"Plain caf", b"hi\rbegin 644 a.txt\n#0V%T\n`\nend\nPlain caf"),
    "uuencoded block in HTML": (b"<p>HTML", b"begin 755 a.bin\n<p>HTML"),
    # Boundaries.
    "text in the root epilogue": (b"--outer--\n", b"--outer--\nlate text\n"),
    "part in the root epilogue": (b"--outer--\n", b"--outer--\n--outer\nContent-Type: text/plain\n\nlate\n--outer--\n"),
    "text in a nested epilogue": (b"--inner--\n", b"--inner--\nlate text\n"),
    "RFC 2231 boundary": (b'boundary="outer"', b"boundary*=us-ascii''outer"),
    "continued boundary": (b'boundary="outer"', b'boundary*0="ou"; boundary*1="ter"'),
    "boundary with leading space": (b"outer", b" outer"),
    "boundary with trailing space": (b"outer", b"outer "),
    "boundary with an asterisk": (b"outer", b"out*er"),
    "non-ASCII boundary": (b"outer", "öuter".encode()),
    "long boundary": (b"outer", b"o" * 71),
    "nested boundary closes the outer one": (b"inner", b"outer--"),
    # Structure and types.
    "attached message": (PDF_TYPE, b"Content-Type: message/rfc822"),
    "delivery status": (PDF_TYPE, b"Content-Type: message/delivery-status"),
    "attached headers": (PDF_TYPE, b"Content-Type: text/rfc822-headers"),
    "digest": (b"multipart/mixed", b"multipart/digest"),
    "unknown multipart": (b"multipart/mixed", b"multipart/x-other"),
    "multipart with a disposition": (OUTER_TYPE, OUTER_TYPE + b"\nContent-Disposition: attachment"),
    "multipart with a name": (OUTER_TYPE, OUTER_TYPE + b"; name=x"),
    "TNEF type": (PDF_TYPE, b"Content-Type: application/ms-tnef"),
    "TNEF name": (b"report.pdf", b"winmail.dat"),
    "TNEF name in a path": (b"report.pdf", b"a/winmail.dat"),
    "AMP": (PDF_TYPE + b'\nContent-Disposition: attachment; filename="report.pdf"', b"Content-Type: text/x-amp-html"),
    "S/MIME": (PDF_TYPE, b"Content-Type: application/pkcs7-mime; smime-type=enveloped-data"),
    "OpenPGP": (OUTER_TYPE, b'Content-Type: multipart/signed; protocol="application/pgp-signature"; boundary="outer"'),
    "unnamed calendar with Content-ID": (b"Content-Type: text/html", b"Content-Type: text/calendar\nContent-ID: <cal@example.com>"),
    "unnamed other text": (b"Content-Type: text/html", b"Content-Type: text/markdown"),
    "unnamed file": (b'; filename="report.pdf"', b""),
    "unnamed inline image": (b'; filename="logo.png"', b""),
    "type without a subtype": (PDF_TYPE, b"Content-Type: pdf"),
    "broken parameter": (PLAIN_TYPE, b"Content-Type: text/plain; charset"),
    "repeated parameter": (PLAIN_TYPE, PLAIN_TYPE + b"; charset=latin1"),
    "unknown disposition": (b"Content-Disposition: attachment", b"Content-Disposition: form-data"),
    # Names.
    "RFC 2231 name": (b'filename="report.pdf"', b"filename*=utf-8''report.pdf"),
    "continued name": (b'filename="report.pdf"', b'filename*0="rep"; filename*1="ort.pdf"'),
    "raw octets in a name": (b"report.pdf", "répört.pdf".encode()),
    "escape in a name": (b"report.pdf", b'rep\\"ort.pdf'),
    "broken encoded word in a name": (b"report.pdf", b"=?utf-8?b?*?="),
    "very long name": (b"report.pdf", b"r" * 1000 + b".pdf"),
    "empty name": (b"report.pdf", b""),
    # Charsets.
    "unknown charset": (b"text/plain; charset=utf-8", b"text/plain; charset=x-unknown"),
    "ANSI charset with dot": (b"text/plain; charset=utf-8", b"text/plain; charset=ANSI_X3.4-1968"),
    "charset with dot": (b"text/plain; charset=utf-8", b"text/plain; charset=iso.8859-1"),
    "charset with colon": (b"text/plain; charset=utf-8", b"text/plain; charset=utf:8"),
    "punycode": (b"text/plain; charset=utf-8", b"text/plain; charset=punycode"),
    "utf-7": (b"text/plain; charset=utf-8", b"text/plain; charset=utf-7"),
    "text that is not in its charset": ("Plain café".encode(), b"Plain caf\xe9"),
    "octets in a us-ascii text": (b"text/plain; charset=utf-8", b"text/plain; charset=us-ascii"),
    # Headers.
    "ambiguous From": (FROM, b"From: alice@example.com <bob@example.com> <carol@example.com>"),
    "From without an address": (FROM, b"From: Alice Example"),
    "raw octets in From": (FROM, b"From: Al\xefce <alice@example.com>"),
    "broken To": (b"To: ", b"To: <<, "),
    "no date": (DATE, b"Date: yesterday"),
    "weekday of another date": (DATE, DATE.replace(b"Mon", b"Tue")),
    "day of no calendar": (DATE, b"Date: 31 Feb 2026 11:00:00 +0200"),
    "zone without a space": (DATE, DATE.replace(b" +0200", b"+0200")),
    "two dates": (DATE, DATE + b"\n" + DATE),
    "broken Resent-Date": (DATE, DATE + b"\nResent-Date: never"),
    "broken date in Received": (b"; Mon, 03 Aug 2026 09:00:01 +0000", b"; Mon, 99 Aug 2026 09:00:01 +0000"),
    "broken encoded word": (b"=?utf-8?q?Caf=C3=A9?=", b"=?x-unknown?q?Caf=C3=A9?="),
    "glued encoded word": (b"=?utf-8?q?Caf=C3=A9?= plans", b"The=?utf-8?q?Caf=C3=A9?=plans"),
    "broken encoded word in a part": (PDF_TYPE, PDF_TYPE + b"\nContent-Description: =?utf-8?b?*?="),
    "raw octets in a header": (b"MIME-Version: 1.0", b"X-Note: \xff\nMIME-Version: 1.0"),
    "parameters over the limits": (PDF_TYPE, PDF_TYPE + b"".join(b"; p%d=1" % number for number in range(60))),
    "header over the limits": (b"MIME-Version: 1.0", b"X-Long: " + b"=?idna?q?a?= " * 900 + b"\nMIME-Version: 1.0"),
}


@pytest.mark.parametrize("row", NOT_CLEAN)
def test_a_message_that_is_not_clean_is_left_to_mail_parser(row: str, mailparser_reads: list[bytes]) -> None:
    old, new = NOT_CLEAN[row]
    assert old in CLEAN
    raw = CLEAN.replace(old, new)
    assert not _assert_parity(raw)
    mailparser_reads.clear()
    mime.parse_eml_bytes(raw, source="m.eml")
    assert mailparser_reads


def test_clean_check_does_not_mutate_part_defects_on_invalid_base64() -> None:
    old, new = NOT_CLEAN["invalid base64 in a body"]
    raw = CLEAN.replace(old, new)
    message = mime._parsed_message(raw)
    before = [list(part.defects) for part in message.walk()]
    assert not mime._is_clean_stdlib_eligible(message, None)
    after = [list(part.defects) for part in message.walk()]
    assert after == before


STILL_CLEAN: dict[str, tuple[bytes, bytes]] = {
    "CRLF": (b"\n", b"\r\n"),
    "no From": (FROM + b"\n", b""),
    "no Date": (DATE + b"\n", b""),
    "two From": (FROM, FROM + b"\nFrom: eve@example.com"),
    "several addresses in From": (FROM, b"From: Alice <alice@example.com>, bob@example.com"),
    "encoded name in From": (FROM, b"From: =?utf-8?b?w4lsw6lvbm9yZQ==?= <e@example.com>"),
    "raw UTF-8 in From": (FROM, "From: Éléonore <e@example.com>".encode()),
    "comment in From": (FROM, b"From: alice@example.com (Alice)"),
    "group in To": (b"To: ", b"To: undisclosed-recipients:;\nReply-To: "),
    "zone name": (DATE, b"Date: Mon, 03 Aug 2026 09:00:00 GMT"),
    "zone comment": (DATE, DATE + b" (CEST)"),
    "date before year changes": (DATE, b"Date: Fri, 01 Jan 2027 00:30:00 +0100"),
    "folded subject": (b" plans", b"\n plans\n\tfor today"),
    "repeated header": (b"MIME-Version: 1.0", b"X-Tag: a\nx-tag: b\nX-TAG: \nMIME-Version: 1.0"),
    "no labels": (PLAIN_TYPE + b"\n" + PLAIN_ENCODING + b"\n", b""),
    "upper case": (b"Encoding: base64", b"Encoding: BASE64"),
    "binary encoding": (b"Encoding: 8bit", b"Encoding: binary"),
    "folded parameters": (PDF_NAME, b'attachment;\n\tfilename="report.pdf";\n size=4;'),
    "encoded word in a name": (b"report.pdf", b"=?utf-8?q?r=C3=A9port=2Epdf?="),
    "parenthesis in a name": (b"report.pdf", b"report (1).pdf"),
    "parenthesis in a name of Content-Type": (PDF_TYPE, PDF_TYPE + b'; name="report (1).pdf"'),
    "boundary with an interior space": (b"outer", b"out er"),
    "unnamed calendar": (b"Content-Type: text/html", b"Content-Type: text/calendar; method=REQUEST"),
    "name in Content-Type": (PDF_TYPE, PDF_TYPE + b'; name="other.pdf"'),
    "same name twice": (b"logo.png", b"report.pdf"),
    "named inline text": (PDF_TYPE + b"\nContent-Disposition: attachment", b"Content-Type: text/plain\nContent-Disposition: inline"),
    "named text": (PDF_TYPE, b"Content-Type: text/plain"),
    "named calendar": (PDF_TYPE, b"Content-Type: text/calendar; method=REQUEST"),
    "invalid base64 in a file": (PNG, PNG[:-3] + b"*="),
    "Content-ID on a text": (PLAIN_TYPE, PLAIN_TYPE + b"\nContent-ID: <text@example.com>"),
    "flowed": (PLAIN_TYPE, PLAIN_TYPE + b"; format=flowed; delsp=yes"),
    "legacy charset": (PLAIN_TYPE, b"Content-Type: text/plain; charset=windows-1251"),
    "characters NFC changes": (b"<p>HTML", b"<p>HTML >\xcc\xb8 \xcd\xbe"),
    "preamble": (OUTER_TYPE + b"\n\n", OUTER_TYPE + b"\n\nThis is a MIME message.\n"),
    "blank epilogue": (b"--outer--\n", b"--outer--\n\n \n"),
    "begin without a mode": (b"Plain caf", b"begin with this\nbegin 64 \nPlain caf"),
    "empty body": ("Plain café".encode(), b""),
}


@pytest.mark.parametrize("row", STILL_CLEAN)
def test_an_ordinary_variation_stays_on_the_fast_path(row: str) -> None:
    old, new = STILL_CLEAN[row]
    assert old in CLEAN
    assert _assert_parity(CLEAN.replace(old, new))


@pytest.mark.parametrize("raw", [b"", b"\n", b"body only", b"Subject: x\n\n", b"Subject: x\nContent-Type: text/html\n\n"])
def test_nearly_empty_messages(raw: bytes) -> None:
    _assert_parity(raw)


def test_a_deeply_nested_message_is_left_to_mail_parser() -> None:
    def nested(depth: int) -> bytes:
        body = b"Content-Type: text/plain\n\ntext\n"
        for level in range(depth):
            mark = b"b%d" % level
            body = b"Content-Type: multipart/mixed; boundary=" + mark + b"\n\n--" + mark + b"\n" + body + b"\n--" + mark + b"--\n"
        return b"Subject: x\n" + body

    assert _assert_parity(nested(mime._MAX_CLEAN_DEPTH))
    assert not _assert_parity(nested(mime._MAX_CLEAN_DEPTH + 1))


@pytest.mark.parametrize("payloads", [False, True])
def test_a_large_message_with_stubbed_files(payloads: bool) -> None:
    file = base64.encodebytes(bytes(range(256)) * 8192)
    raw = CLEAN.replace(PNG, file.strip())
    assert len(raw) >= mime.LARGE_MESSAGE_THRESHOLD
    assert _eligible(raw)
    assert _parsed(raw, fast=True, payloads=payloads) == _parsed(raw, fast=False, payloads=payloads)


@pytest.mark.parametrize("name", ["mime_tree", "_decode_body_payload", "parse", "__getattribute__"])
def test_a_changed_mail_parser_is_asked(name: str, monkeypatch: pytest.MonkeyPatch, mailparser_reads: list[bytes]) -> None:
    original = getattr(mailparser.MailParser, name)
    changed = property(original.fget) if isinstance(original, property) else lambda *args: original(*args)
    monkeypatch.setattr(mailparser.MailParser, name, changed, raising=False)
    mime.parse_eml_bytes(CLEAN, source="m.eml")
    assert mailparser_reads == [CLEAN]


def test_a_changed_parse_function_is_asked(monkeypatch: pytest.MonkeyPatch, mailparser_reads: list[bytes]) -> None:
    original = mailparser.parse_from_bytes
    monkeypatch.setattr(mailparser, "parse_from_bytes", lambda raw: original(raw))
    mime.parse_eml_bytes(CLEAN, source="m.eml")
    assert mailparser_reads == [CLEAN]


# --------------------------------------------------------------------------
# Generated messages
# --------------------------------------------------------------------------

WORDS = st.text(st.sampled_from("abz AZ09.,'-_&;:()<>@\"\\é漢ñ\u0301>\u0338\u037e"), max_size=24)
LINES = st.lists(
    st.text(st.sampled_from("ab <>=.-&;#*`é漢ñ\u0301\u0338\u037e\t "), max_size=90), max_size=5,
).map("\n".join)
NAMES = st.text(st.sampled_from("abz AZ09.,'-_()é漢ñ\u0301"), min_size=1, max_size=20).filter(str.strip)
HTML = LINES.map(lambda text: f"<html><body><p>{text}</p></body></html>")
CHARSETS = st.sampled_from(["utf-8", "us-ascii", "iso-8859-1", "windows-1252", "shift_jis", "gb18030", "koi8-r"])
ENCODINGS = st.sampled_from(["quoted-printable", "base64", "8bit", None])
HEADER_TEXT = WORDS.map(lambda text: " ".join(text.split()))


def _set_text(part: EmailMessage, draw: st.DrawFn, text: str, subtype: str) -> None:
    charset = draw(CHARSETS)
    try:
        text.encode(charset)
    except UnicodeEncodeError:
        charset = "utf-8"
    options = {"cte": encoding} if (encoding := draw(ENCODINGS)) is not None else {}
    part.set_content(text, subtype=subtype, charset=charset, **options)
    if subtype == "plain" and draw(st.booleans()):
        part.set_param("format", "flowed")


@st.composite
def messages(draw: st.DrawFn) -> bytes:
    message = EmailMessage(policy=draw(st.sampled_from([SMTP, SMTP.clone(linesep="\n"), SMTP.clone(utf8=True)])))
    message["From"] = f'"{draw(st.from_regex(r"[A-Za-z0-9é ,.]{1,12}", fullmatch=True))}" <alice@example.com>'
    message["To"] = draw(st.sampled_from(["bob@example.com", "Bob B <bob@example.com>, carol@example.com", "team:;"]))
    message["Subject"] = draw(HEADER_TEXT)
    message["Date"] = draw(st.datetimes(
        min_value=mime.datetime(1971, 1, 1), max_value=mime.datetime(2100, 1, 1),
        timezones=st.sampled_from([mime.timezone.utc, mime.timezone(mime.timedelta(hours=-3, minutes=-30))]),
    ).map(lambda moment: moment.replace(microsecond=0)))
    if draw(st.booleans()):
        message["X-Note"] = draw(HEADER_TEXT)
    kind = draw(st.sampled_from(["plain", "html", "alternative"]))
    _set_text(message, draw, draw(LINES if kind != "html" else HTML), "html" if kind == "html" else "plain")
    if kind == "alternative":
        other = EmailMessage(policy=message.policy)
        _set_text(other, draw, draw(HTML), "html")
        del other["MIME-Version"]
        message.make_alternative()
        message.attach(other)
        if draw(st.booleans()):
            other.add_related(
                draw(st.binary(max_size=60)), "image", "png", cid="<logo@example.com>",
                filename=draw(NAMES), disposition="inline",
            )
    for data, name, (maintype, subtype) in draw(st.lists(st.tuples(
        st.binary(max_size=80), NAMES,
        st.sampled_from([("application", "pdf"), ("application", "octet-stream"), ("text", "csv"), ("image", "png")]),
    ), max_size=3)):
        message.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    if draw(st.booleans()):
        message.add_attachment(
            f"BEGIN:VCALENDAR\nBEGIN:VEVENT\nSUMMARY:{draw(st.sampled_from(['Plan', 'Café']))}\n"
            "DTSTART:20260803T090000Z\nEND:VEVENT\nEND:VCALENDAR\n",
            subtype="calendar", filename="invite.ics",
        )
    for index, part in enumerate(message.walk()):
        if part.is_multipart():
            part.set_boundary(f"=_part_{index}")  # The email package makes random ones.
    return message.as_bytes()


@settings(max_examples=120)
@given(messages())
def test_generated_message_parity(raw: bytes) -> None:
    _assert_parity(raw)


MUTATIONS = [
    b"", b"(", b'"', b";", b"*", b"=?utf-8?q?a?=", b"\n", b"\n\t", b"\r", b" ", b"--", b"--outer\n", b"--inner--\n",
    b"\xff", b"\xc3\xa9", b"\\", b"<", b",", b"begin 644 x\n", b"Content-Type: text/html\n", b"\x00", b"\x0c", b"\x85",
]


@settings(max_examples=250)
@given(st.lists(st.tuples(
    st.integers(0, len(CLEAN)), st.integers(0, 6), st.sampled_from(MUTATIONS),
), min_size=1, max_size=3))
def test_damaged_message_parity(changes: list[tuple[int, int, bytes]]) -> None:
    """Whatever is done to the clean message, the two readings stay equal."""
    raw = CLEAN
    for start, length, new in changes:
        raw = raw[:start] + new + raw[start + length:]
    _assert_parity(raw)


def test_generated_messages_take_the_fast_path() -> None:
    seen: list[bool] = []

    @settings(max_examples=60, database=None)
    @given(messages())
    def count(raw: bytes) -> None:
        seen.append(_eligible(raw))

    count()
    # The rest has RFC 2231 names, which mail-parser reads.
    assert sum(seen) > len(seen) * 0.4


# --------------------------------------------------------------------------
# The helpers against mail-parser's own functions
# --------------------------------------------------------------------------


@settings(max_examples=300)
@given(st.text(st.sampled_from("ab Z0.-_+'\",<>@;:()\\\n\t=?é"), max_size=40))
@example("a <b@c.d>, e@f")
@example('"a, b" <c@d>')
@example('"a  b" <c@d>')
@example("a@b <a@b>")
@example("a@b,c@d")
@example("a <b@c.d>,")
def test_addresses_are_those_of_mail_parser(value: str) -> None:
    clean = mime._clean_addresses(value)
    defects: list[Any] = []
    parsed = get_addresses(value, defects=defects, decode_names=True)
    if clean is None:
        assert defects
    else:
        assert not defects
        assert clean == [("" if name == address else name, address) for name, address in parsed if address]


_SIMPLE_NAME = st.from_regex(r"[A-Za-z0-9]{1,4}( [A-Za-z0-9]{1,4}){0,2}", fullmatch=True)
_QUOTED_NAME = st.from_regex(r"\"[A-Za-z0-9,.'_-]{1,4}( [A-Za-z0-9,.'_-]{1,4}){0,2}\"", fullmatch=True)
_SIMPLE_ADDRESS = st.from_regex(r"[a-zA-Z0-9_+-]{1,3}(\.[a-z0-9_+-]{1,3})?@[A-Za-z0-9-]{1,3}(\.[a-z0-9-]{1,3})?", fullmatch=True)


@settings(max_examples=300)
@given(st.lists(
    st.one_of(_SIMPLE_ADDRESS, st.builds("{} <{}>".format, st.one_of(_SIMPLE_NAME, _QUOTED_NAME), _SIMPLE_ADDRESS)),
    min_size=1, max_size=4,
).map(", ".join))
def test_simple_addresses_are_those_of_mail_parser(value: str) -> None:
    defects: list[Any] = []
    parsed = get_addresses(value, defects=defects, decode_names=True)
    assert not defects
    assert mime._clean_addresses(value) == [("" if name == address else name, address) for name, address in parsed if address]


@settings(max_examples=300)
@given(
    st.sampled_from(["", "Mon, ", "Thu, ", "Sun, ", "mon, ", "Mon,"]), st.integers(0, 32),
    st.sampled_from(["Jan", "Feb", "Dec", "jan", "Foo"]), st.sampled_from(["1899", "1900", "2024", "2026", "9999", "26"]),
    st.sampled_from(["00:00:00", "23:59:59", "23:59:60", "24:00:00", "11:30"]),
    st.sampled_from(["+0000", "-0000", "+0200", "-1130", "+9959", "+0060", "GMT", "UTC", "EST", "Z", "+0200 (CEST)", "", "(x)"]),
)
def test_dates_are_those_of_mail_parser(weekday: str, day: int, month: str, year: str, time: str, zone: str) -> None:
    value = f"{weekday}{day} {month} {year} {time} {zone}"
    clean = mime._clean_date(value)
    if clean is not None:
        result = parse_mail_date(value)
        assert (clean, clean.isoformat(), result.reasons) == (result.value, result.value and result.value.isoformat(), ())


@settings(max_examples=300)
@given(st.text(st.sampled_from("ab =?_\n\t\r\x00\x0c\x85\xa0é\udcc3\udca9"), max_size=20), st.booleans())
@example("=?utf-8?q?a?= =?utf-8?q?b?=", False)
def test_header_text_is_that_of_mail_parser(value: str, encoded: bool) -> None:
    value = f"{value} =?utf-8?q?{value.encode('utf-8', 'surrogateescape').hex()}?=" if encoded else value
    defects: list[Any] = []
    expected = decode_header_part(value, defects=defects)
    assert mime._clean_header_text("x-note", value) == (None if defects else expected)


# --------------------------------------------------------------------------
# Takeout headers
# --------------------------------------------------------------------------

LABELS = b"X-Gmail-Labels: Inbox,Work\n"
TAKEOUT: dict[str, tuple[bytes, bool]] = {
    "one of each": (b"X-GM-THRID: 12\n" + LABELS + b"Message-ID: <a@b>\n", True),
    "repeated": (b"X-GM-THRID: 12\n" + LABELS + b"X-Gmail-Labels: Sent\nx-gm-thrid: 13\nMessage-ID: <a@b>\nMessage-Id: <c@d>\n", True),
    "encoded labels": (b"X-Gmail-Labels: =?UTF-8?Q?Bo=C3=AEte_de_r=C3=A9ception,Work?=\n" + LABELS, True),
    "encoded labels on two lines": (b"X-Gmail-Labels: =?UTF-8?Q?Caf=C3=A9,?=\n =?UTF-8?Q?Work?=\n" + LABELS, True),
    "folded labels": (b"X-Gmail-Labels: Inbox,\n Work\n" + LABELS, True),
    "raw UTF-8 labels": ("X-Gmail-Labels: Café\n".encode() + LABELS, True),
    "hidden characters": ("X-Gmail-Labels: In\u200bbox\nMessage-ID: <a\u200b@b>\n".encode() + LABELS, True),
    "empty first value": (b"X-Gmail-Labels:\n" + LABELS, True),
    "missing": (b"Subject: x\n", True),
    "no header": (b"", True),
    "multipart": (LABELS + LABELS + b'Content-Type: multipart/mixed; boundary="b"\n', True),
    "CRLF": ((LABELS + LABELS + b"X-GM-THRID: 12\n").replace(b"\n", b"\r\n"), True),
    "broken later copy": (LABELS + b"X-Gmail-Labels: =?utf-8?b?*?=\n", True),
    "broken first copy": (b"X-Gmail-Labels: =?utf-8?b?*?=\n" + LABELS, False),
    "octets that are not UTF-8": (b"X-Gmail-Labels: \xff\n" + LABELS, False),
    "line without a colon": (LABELS + b"no header\n" + LABELS, False),
    "starts with a continuation": (b" Inbox\n" + LABELS + LABELS, False),
    "header over the limits": (LABELS + LABELS + b"X-Long: " + b"=?idna?q?a?= " * 900 + b"\n", False),
}


def _first_values(block: bytes, *, fast: bool, strip: bool) -> list[tuple[str, str]]:
    with _fast_path(fast):
        return list(mbox_import._first_header_values(block, strip_hidden_text=strip).items())


@pytest.mark.parametrize("row", TAKEOUT)
def test_takeout_header_parity(row: str, mailparser_reads: list[bytes]) -> None:
    block, clean = TAKEOUT[row]
    for strip in (False, True):
        expected = _first_values(block, fast=False, strip=strip)
        mailparser_reads.clear()
        assert _first_values(block, fast=True, strip=strip) == expected
        assert mailparser_reads == ([] if clean else [block])
    parsed = mime.read_with_mailparser(block, BytesParser(policy=MAIL_POLICY).parsebytes(block))
    assert {field for field, _ in expected} == {
        field for header, field in mbox_import._TAKEOUT_HEADER_FIELDS if header in {name.lower() for name in parsed.headers}
    }


@settings(max_examples=200)
@given(st.lists(st.sampled_from([
    LABELS, b"X-GM-THRID: 1\n", b"x-gm-thrid:2\n", b"Message-ID: <a@b>\n", b"Message-ID : <c@d>\n", b"Subject: x\n",
    b"X-Gmail-Labels: =?utf-8?b?w6k=?=\n", b"X-Gmail-Labels: a=?utf-8?q?b?=c\n", b" folded\n", b"\tX-GM-THRID: 3\n",
    b"broken\n", b"\xff: x\n", b"X-Gmail-Labels: \xc3\xa9\n", b"From x\n", b": x\n", b"X: a\rX-GM-THRID: 4\n",
]), max_size=6).map(b"".join), st.booleans())
def test_generated_takeout_header_parity(block: bytes, strip: bool) -> None:
    assert _first_values(block, fast=True, strip=strip) == _first_values(block, fast=False, strip=strip)
