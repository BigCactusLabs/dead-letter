"""Body text keeps the characters its part decodes to, so no syntax appears or disappears."""

import base64
import quopri
import time
from contextlib import closing
from email.parser import BytesParser
from pathlib import Path
from unicodedata import normalize

import mailparser
import pytest
import yaml

from dead_letter.core import ConvertOptions, convert, convert_mbox, convert_to_bundle
from dead_letter.core._pipeline import _build_pipeline_snapshot
from dead_letter.core.charset_labels import MAIL_POLICY
from dead_letter.core.mime import _with_texts_as_sent, parse_eml_bytes, read_with_mailparser
from dead_letter.core.types import ThreadMode

HEAD = b"From: a@example.com\nTo: b@example.com\nSubject: t\nMIME-Version: 1.0\n"
PDF = b'Content-Type: application/pdf; name="a.pdf"\nContent-Transfer-Encoding: base64\n\nJVBERg==\n'
OVERLAY = "\u0338"  # Combining solidus: NFC joins it to "<", "=" and ">".
GREEK_SEMICOLON = "\u037e"  # NFC writes ";".
GREEK_VARIA = "\u1fef"  # NFC writes a backtick.
KELVIN = "\u212a"  # NFC writes "K".


def _part(kind: str, body: str, encoding: str = "8bit", charset: str = "utf-8") -> bytes:
    data = body.encode(charset)
    if encoding == "base64":
        data = base64.encodebytes(data)
    elif encoding == "quoted-printable":
        data = quopri.encodestring(data)
    label = f"Content-Type: text/{kind}; charset={charset}\nContent-Transfer-Encoding: {encoding}\n\n"
    return label.encode() + data + b"\n"


def _alternative(kind: str, body: str) -> bytes:
    plain = b"" if kind == "plain" else b"--b\n" + _part("plain", "other")
    return HEAD + b"Content-Type: multipart/alternative; boundary=b\n\n" + plain + b"--b\n" + _part(kind, body) + b"--b--\n"


def _nested(kind: str, body: str) -> bytes:
    return (
        HEAD + b"Content-Type: multipart/mixed; boundary=o\n\n--o\n"
        + _alternative(kind, body).removeprefix(HEAD) + b"--o\n" + PDF + b"--o--\n"
    )


def _mixed(kind: str, body: str) -> bytes:
    return (
        HEAD + b"Content-Type: multipart/mixed; boundary=b\n\n--b\n" + _part("html", "<p>first</p>")
        + b"--b\n" + _part(kind, body) + b"--b--\n"
    )


def _attached(kind: str, body: str) -> bytes:
    return (
        HEAD + b"Content-Type: multipart/mixed; boundary=b\n\n--b\n" + _part("plain", "outer")
        + b"--b\nContent-Type: message/rfc822\n\n" + HEAD + _part(kind, body) + b"--b--\n"
    )


def _attached_twice(kind: str, body: str) -> bytes:
    return (
        HEAD + b"Content-Type: multipart/mixed; boundary=c\n\n--c\nContent-Type: message/rfc822\n\n"
        + _attached(kind, body) + b"--c--\n"
    )


def _unclosed(kind: str, body: str) -> bytes:
    return HEAD + b"Content-Type: multipart/mixed; boundary=b\n\n--b\n" + PDF + b"--b\n" + _part(kind, body)


def _after_the_close(kind: str, body: str) -> bytes:
    """A part only mail-parser finds, after the closing boundary."""
    return (
        HEAD + b"Content-Type: multipart/mixed; boundary=b\n\n--b\n" + PDF
        + b"--b--\n\n--b\n" + _part(kind, body) + b"--b--\n"
    )


def _inner_boundary_closes(kind: str, body: str) -> bytes:
    """The first delimiter of the inner multipart closes the outer one."""
    return (
        HEAD + b"Content-Type: multipart/mixed; boundary=b\n\n--b\n" + PDF
        + b'--b\nContent-Type: multipart/mixed; boundary="b--"\n\n--b--\n' + _part(kind, body) + b"--b----\n--b--\n"
    )


def _wrong_boundary(kind: str, body: str) -> bytes:
    return HEAD + b"Content-Type: multipart/mixed; boundary=b\n\n--other\n" + _part(kind, body) + b"--other--\n"


PLACES = {
    "8bit": lambda kind, body: HEAD + _part(kind, body),
    "quoted-printable": lambda kind, body: HEAD + _part(kind, body, "quoted-printable"),
    "base64": lambda kind, body: HEAD + _part(kind, body, "base64"),
    "utf-16": lambda kind, body: HEAD + _part(kind, body, "base64", "utf-16"),
    "alternative": _alternative,
    "nested": _nested,
    "mixed": _mixed,
    "attached": _attached,
    "attached twice": _attached_twice,
    "unclosed": _unclosed,
    "after the close": _after_the_close,
    "inner boundary closes": _inner_boundary_closes,
}


def _html(body: str) -> str:
    return f"<html><body><p>TOP</p>{body}</body></html>"


def _markdown(tmp_path: Path, raw: bytes, **options: bool) -> str:
    source = tmp_path / "m.eml"
    source.write_bytes(raw)
    result = convert(source, output=tmp_path / "m.md", options=ConvertOptions(**options))
    assert result.success, result.error
    assert result.output is not None
    return result.output.read_text(encoding="utf-8").split("\n---\n", 1)[1]


# (HTML, whether a mail client shows SAMPLE), checked with Google Chrome 159.
HIDDEN_OR_SHOWN = {
    "tag end, then hidden": (f'<p style="color:#000">{OVERLAY}<span style="display:none">SAMPLE</span></p>', False),
    "tag end, then shown": (f'<p style="color:#000">{OVERLAY}SAMPLE</p>', True),
    "no declaration end, hidden": (f'<p style="display:none;x:y{GREEK_SEMICOLON}display:block">SAMPLE</p>', False),
    "no declaration end, shown": (f'<p style="x:y{GREEK_SEMICOLON}display:none">SAMPLE</p>', True),
    "kelvin in keyword, hidden": (f'<p style="display:none;display:bloc{KELVIN}">SAMPLE</p>', False),
}


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("row", HIDDEN_OR_SHOWN)
def test_hidden_text_is_judged_on_the_characters_sent(tmp_path, place, row):
    body, shown = HIDDEN_OR_SHOWN[row]
    markdown = _markdown(tmp_path, PLACES[place]("html", _html(body)))
    assert "TOP" in markdown
    assert ("SAMPLE" in markdown) is shown


# The visible text and the links of each, as Google Chrome 159 reads the HTML.
AS_A_BROWSER_READS = {
    "tag end after a value": (f'<p>TOP<span style="display:none"{OVERLAY}>SAMPLE</span>END</p>', "TOPEND"),
    "tag end after a name": (f'<p>TOP<span style="display:none">SAMPLE</span>{OVERLAY}END</p>', f"TOP{OVERLAY}END"),
    "unquoted value": (f'<p>TOP<span title={OVERLAY}x style="display:none">SAMPLE</span>END</p>', "TOPEND"),
    "not a quoted value": (f'<p>TOP<span style={OVERLAY}"display:none">SAMPLE</span>END</p>', "TOPSAMPLEEND"),
    "not a tag": (f"<p>TOP <{OVERLAY}b>SAMPLE</p>", f"TOP <{OVERLAY}b>SAMPLE"),
    "address starts with it": (f"<p><a href={OVERLAY}x>SAMPLE</a></p>", "[SAMPLE](%CC%B8x)"),
    "address ends with it": (f"<p><a href=x{OVERLAY} >SAMPLE</a></p>", "[SAMPLE](x%CC%B8)"),
    "query value": (
        f'<p><a href="https://example.com/?a={OVERLAY}x">SAMPLE</a></p>', "[SAMPLE](https://example.com/?a=%CC%B8x)",
    ),
    "comment end": (f"<p>TOP<!-- c -->{OVERLAY}SAMPLE</p>", f"TOP{OVERLAY}SAMPLE"),
}


@pytest.mark.parametrize("row", AS_A_BROWSER_READS)
def test_tags_are_read_as_a_browser_reads_them(tmp_path, row):
    body, expected = AS_A_BROWSER_READS[row]
    assert _markdown(tmp_path, HEAD + _part("html", f"<html><body>{body}</body></html>")).strip() == expected


CHANGED_TEXTS = {
    "grave accents": f"a{GREEK_VARIA}b{GREEK_VARIA}c",
    "combining accent": "cafe\u0301 end",
    "angstrom and ohm": "x \u212b y \u2126 z",
    "kelvin": f"300 {KELVIN} end",
}


@pytest.mark.parametrize("strip_hidden_text", [True, False])
@pytest.mark.parametrize("kind", ["plain", "html"])
@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("row", CHANGED_TEXTS)
def test_text_is_written_as_sent(tmp_path, place, kind, row, strip_hidden_text):
    text = CHANGED_TEXTS[row]
    assert normalize("NFC", text) != text
    body = f"<html><body><p>{text}</p></body></html>" if kind == "html" else text
    markdown = _markdown(tmp_path, PLACES[place](kind, body), strip_hidden_text=strip_hidden_text)
    assert text in markdown
    assert "`" not in markdown


@pytest.mark.parametrize("raw", [
    HEAD + _part("markdown", CHANGED_TEXTS["grave accents"]),
    HEAD + _part("markdown", CHANGED_TEXTS["grave accents"], "base64"),
    HEAD + _part("markdown", CHANGED_TEXTS["grave accents"], "base64", "utf-16"),
    _wrong_boundary("plain", CHANGED_TEXTS["grave accents"]),
    _after_the_close("markdown", CHANGED_TEXTS["grave accents"]),
], ids=["8bit", "base64", "utf-16", "wrong boundary", "after the close"])
def test_other_text_shown_as_body_is_written_as_sent(tmp_path, raw):
    markdown = _markdown(tmp_path, raw)
    assert CHANGED_TEXTS["grave accents"] in markdown
    assert "`" not in markdown


def test_text_without_a_usable_label_is_written_as_sent(tmp_path):
    data = CHANGED_TEXTS["grave accents"].encode()
    for label in (b"", b"; charset=us-ascii", b"; charset=x-unknown", b"; charset=punycode"):
        raw = HEAD + b"Content-Type: text/plain" + label + b"\nContent-Transfer-Encoding: 8bit\n\n" + data
        assert CHANGED_TEXTS["grave accents"] in _markdown(tmp_path, raw)
    undecodable = HEAD + _part("plain", CHANGED_TEXTS["grave accents"] + " @").replace(b"@", b"\xff")
    assert CHANGED_TEXTS["grave accents"] + " \ufffd" in _markdown(tmp_path, undecodable)


def test_the_kelvin_sign_reaches_css_as_sent():
    html = _html(f'<p style="display:none;display:bloc{KELVIN}">SAMPLE</p>')
    for place, mail in PLACES.items():
        parsed = parse_eml_bytes(mail("html", html), source="m.eml")
        while parsed.embedded_messages:
            parsed = parsed.embedded_messages[0]
        assert f"display:bloc{KELVIN}" in (parsed.html_body or ""), place


@pytest.mark.parametrize("strip_hidden_text", [True, False])
@pytest.mark.parametrize("encoding", ["8bit", "quoted-printable", "base64"])
def test_calendar_text_is_written_as_sent(tmp_path, encoding, strip_hidden_text):
    text = CHANGED_TEXTS["grave accents"]
    calendar = (
        f"BEGIN:VCALENDAR\nVERSION:2.0\nBEGIN:VEVENT\nSUMMARY:{text}\nDESCRIPTION:{text}\n"
        "DTSTART:20261221T100000Z\nEND:VEVENT\nEND:VCALENDAR\n"
    )
    raw = (
        HEAD + b"Content-Type: multipart/mixed; boundary=b\n\n--b\n" + _part("plain", text)
        + b"--b\n" + _part("calendar", calendar, encoding) + b"--b--\n"
    )
    assert text in _markdown(tmp_path, raw, strip_hidden_text=strip_hidden_text)
    front_matter = yaml.safe_load((tmp_path / "m.md").read_text(encoding="utf-8").split("---\n")[1])
    # This description repeats the plain-text body, so it gets no section of its own.
    assert front_matter["calendar"] == [f"{text} (2026-12-21T10:00:00+00:00)"]


@pytest.mark.parametrize("place", PLACES)
def test_mbox_records_are_written_as_sent(tmp_path, place):
    def record(body: str) -> bytes:
        return b"From a@example.com Mon Dec 21 10:00:00 2026\n" + PLACES[place]("html", _html(body)) + b"\n"

    accents = CHANGED_TEXTS["grave accents"]
    archive = tmp_path / "a.mbox"
    archive.write_bytes(record(f"<p>{accents}</p>") + b"".join(record(body) for body, _ in HIDDEN_OR_SHOWN.values()))
    with closing(convert_mbox(archive, output=tmp_path / "out")) as rows:
        texts = [row.output.read_text(encoding="utf-8") for row in rows]
    assert accents in texts[0]
    assert ["SAMPLE" in text for text in texts[1:]] == [shown for _, shown in HIDDEN_OR_SHOWN.values()]


@pytest.mark.parametrize("place", sorted(set(PLACES) - {"attached", "attached twice"}))
def test_pipeline_zones_read_text_as_sent(tmp_path, place):
    def zones(body: str) -> str:
        source = tmp_path / "m.eml"
        source.write_bytes(PLACES[place]("html", _html(body)))
        *_, threaded = _build_pipeline_snapshot(
            source, ConvertOptions(dry_run=True, thread_mode=ThreadMode.STRUCTURED)
        )
        return "\n".join(zone.content for zone in threaded.zones)

    assert CHANGED_TEXTS["grave accents"] in zones(f"<p>{CHANGED_TEXTS['grave accents']}</p>")
    for body, shown in HIDDEN_OR_SHOWN.values():
        assert ("SAMPLE" in zones(body)) is shown


def test_an_inline_image_is_found_by_its_content_id_as_sent(tmp_path):
    cid = "re\u0301sume\u0301@example.com"
    image = f"Content-Type: image/png\nContent-ID: <{cid}>\nContent-Transfer-Encoding: base64\n\n".encode()
    raw = (
        HEAD + b"Content-Type: multipart/related; boundary=b\n\n--b\n"
        + _part("html", f'<p>TOP</p><img alt="pic" width="400" height="300" src="cid:{cid}">')
        + b"--b\n" + image + base64.encodebytes(b"\x89PNG\r\n\x1a\n" + bytes(400)) + b"--b--\n"
    )
    assert "![pic](data:image/png;base64," in _markdown(tmp_path, raw, embed_inline_images=True)


@pytest.mark.parametrize("header", [
    'Content-Type: application/pdf\nContent-Disposition: attachment; filename="{}"',
    'Content-Type: application/pdf; name="{}"',
])
def test_an_attachment_after_the_close_keeps_its_declared_name(tmp_path, header):
    names = [f"a.p{KELVIN}g", "a.pKg", "cafe\u0301.pdf", "caf\u00e9.txt", f"b/c?{KELVIN}.pdf", "plain.pdf"]
    late = "".join(
        f"--b\n{header.format(name)}\nContent-Transfer-Encoding: base64\n\nJVBE{index}g==\n"
        for index, name in enumerate(names)
    )
    raw = (
        HEAD + b"Content-Type: multipart/mixed; boundary=b\n\n--b\n" + _part("plain", "body")
        + b"--b--\n\n" + late.encode() + b"--b--\n"
    )
    source = tmp_path / "m.eml"
    source.write_bytes(raw)
    result = convert_to_bundle(source, bundle_root=tmp_path / "out", source_handling="copy")
    assert result.success, result.error
    front_matter = yaml.safe_load((tmp_path / "out" / "m" / "message.md").read_text(encoding="utf-8").split("---\n")[1])
    expected = [*names[:4], f"c_{KELVIN}.pdf", "plain.pdf"]
    assert front_matter["attachments"] == expected
    folder = tmp_path / "out" / "m" / "attachments"
    for index, name in enumerate(expected):
        if name != "a.pKg":  # Some file systems read it as the same name as the first.
            assert (folder / name).read_bytes() == base64.b64decode(f"JVBE{index}g==")


def test_saved_files_hold_the_bytes_sent(tmp_path):
    text = "".join(CHANGED_TEXTS.values()) + f"<p>{OVERLAY}"
    inner = HEAD + _part("html", text)
    parts = {
        "a.txt": (b"text/plain; charset=utf-8", text.encode()),
        "b.html": (b"text/html; charset=utf-8", text.encode()),
        "c.csv": (b"text/csv; charset=utf-16", text.encode("utf-16")),
        "d.eml": (b"message/rfc822", inner),
        "e.ics": (b"text/calendar; charset=utf-8", text.encode()),
    }
    raw = HEAD + b"Content-Type: multipart/mixed; boundary=b\n\n--b\n" + _part("plain", text) + b"".join(
        b"--b\nContent-Type: " + kind + b'\nContent-Disposition: attachment; filename="' + name.encode()
        + b'"\nContent-Transfer-Encoding: '
        + (b"8bit\n\n" + data if name == "d.eml" else b"base64\n\n" + base64.encodebytes(data)) + b"\n"
        for name, (kind, data) in parts.items()
    ) + b"--b--\n"
    source = tmp_path / "m.eml"
    source.write_bytes(raw)
    result = convert_to_bundle(source, bundle_root=tmp_path / "out", source_handling="copy")
    assert result.success, result.error
    saved = {path.name: path.read_bytes() for path in (tmp_path / "out" / "m").rglob("*") if path.is_file()}
    assert saved["m.eml"] == raw
    assert {name: saved[name] for name in parts} == {name: data for name, (_, data) in parts.items()}


@pytest.mark.parametrize("place", sorted(set(PLACES) - {"after the close", "inner boundary closes"}))
def test_text_that_nfc_keeps_is_read_once(tmp_path, place):
    body = _html('<p style="color:#000">caf\u00e9<span style="display:none">SAMPLE</span></p>')
    raw = PLACES[place]("html", body)
    markdown = _markdown(tmp_path, raw)
    assert "caf\u00e9" in markdown
    assert "SAMPLE" not in markdown
    if place not in {"attached", "attached twice", "utf-16"}:  # Their bodies are not taken from mail-parser.
        parsed = read_with_mailparser(raw, BytesParser(policy=MAIL_POLICY).parsebytes(raw))
        assert _with_texts_as_sent(parsed) is parsed


# What a mail-parser release can do to the two methods the second reading replaces.
RELEASES = ["renamed", "another argument", "normalized later", "normalized and trimmed", "raises"]


@pytest.fixture
def another_release(monkeypatch):
    """Make MailParser act as such a release, for the plain class and for every subclass."""
    parser = mailparser.MailParser
    replaced = ("_decode_body_payload", "_decode_part_headers")

    def install(release: str) -> None:
        def lookup(self, name):
            if release == "raises" and name == "parse" and type(self) is not parser:
                raise TypeError("a subclass is not supported")
            if name not in replaced or type(self) is parser:
                return object.__getattribute__(self, name)
            if release in {"renamed", "raises"}:  # Its own methods run under names no subclass has.
                return getattr(parser, name).__get__(self)
            method = object.__getattribute__(self, name)
            if release == "another argument":
                return lambda *args: method(*args, None)
            if name == "_decode_part_headers":
                return method
            end = "" if release == "normalized later" else " trimmed"
            return lambda *args: normalize("NFC", method(*args)) + end

        monkeypatch.setattr(parser, "__getattribute__", lookup, raising=False)

    return install


@pytest.mark.parametrize("release", RELEASES)
@pytest.mark.parametrize("place", PLACES)
def test_body_text_is_as_sent_with_another_mail_parser_release(tmp_path, another_release, release, place):
    bodies = [_html(body) for body, _ in HIDDEN_OR_SHOWN.values()]
    mails = [PLACES[place]("html", body) for body in bodies]
    mails += [PLACES[place](kind, CHANGED_TEXTS[row]) for kind in ("plain", "html") for row in CHANGED_TEXTS]
    before = [_markdown(tmp_path, raw) for raw in mails]
    another_release(release)
    after = [_markdown(tmp_path, raw) for raw in mails]
    assert after == before
    hidden_count = len(HIDDEN_OR_SHOWN)
    assert ["SAMPLE" in text for text in after[:hidden_count]] == [shown for _, shown in HIDDEN_OR_SHOWN.values()]
    assert all(
        CHANGED_TEXTS["grave accents"] in after[index] and "`" not in after[index]
        for index in (hidden_count, hidden_count + len(CHANGED_TEXTS))
    )


@pytest.mark.parametrize("release", RELEASES)
@pytest.mark.parametrize("place", [*PLACES, "other text", "other text after the close"])
def test_text_that_nfc_keeps_is_the_same_with_another_mail_parser_release(tmp_path, another_release, release, place):
    text = "caf\u00e9 1 = 1 \u5fae"
    kind = "markdown" if place.startswith("other") else "html"
    build = {"other text": PLACES["base64"], "other text after the close": _after_the_close}.get(place) or PLACES[place]
    raw = build(kind, text if kind == "markdown" else _html(f'<p>{text}</p><p style="display:none">SAMPLE</p>'))
    before = _markdown(tmp_path, raw)
    another_release(release)
    assert text in before
    assert _markdown(tmp_path, raw) == before


@pytest.mark.parametrize("place", PLACES)
def test_a_body_text_no_part_accounts_for_is_not_used(tmp_path, monkeypatch, place):
    decode = mailparser.MailParser._decode_body_payload
    monkeypatch.setattr(
        mailparser.MailParser, "_decode_body_payload", lambda self, *args: "REWRITTEN " + normalize("NFC", decode(self, *args)),
    )
    monkeypatch.setattr("dead_letter.core.mime._read_again", lambda message: None)
    for body, shown in HIDDEN_OR_SHOWN.values():
        markdown = _markdown(tmp_path, PLACES[place]("html", _html(body)))
        assert "TOP" in markdown
        assert "REWRITTEN" not in markdown
        assert ("SAMPLE" in markdown) is shown
    markdown = _markdown(tmp_path, PLACES[place]("plain", CHANGED_TEXTS["grave accents"]))
    assert CHANGED_TEXTS["grave accents"] in markdown
    assert "REWRITTEN" not in markdown


@pytest.mark.parametrize("release", RELEASES)
@pytest.mark.parametrize("build", [PLACES["base64"], _after_the_close])
def test_other_text_is_as_sent_with_another_mail_parser_release(tmp_path, another_release, release, build):
    another_release(release)
    markdown = _markdown(tmp_path, build("markdown", CHANGED_TEXTS["grave accents"]))
    assert CHANGED_TEXTS["grave accents"] in markdown
    assert "`" not in markdown


@pytest.mark.parametrize("subtype", ["application/json", "text/markdown"])
def test_text_labelled_idna_is_the_same_with_another_mail_parser_release(tmp_path, another_release, subtype):
    data = base64.b64encode(b"xn--caf-dma")
    raw = HEAD + f"Content-Type: {subtype}; charset=IDNA\nContent-Transfer-Encoding: base64\n\n".encode() + data
    before = _markdown(tmp_path, raw)
    assert before.strip() == ("xn--caf-dma" if subtype == "application/json" else "caf\u00e9")
    another_release("renamed")
    assert _markdown(tmp_path, raw) == before


@pytest.mark.parametrize("release", RELEASES)
def test_an_attachment_after_the_close_is_kept_with_another_mail_parser_release(tmp_path, another_release, release):
    another_release(release)
    late = PDF.replace(b"a.pdf", "caf\u00e9 e\u0301.pdf".encode())
    # An RFC 2231 value is final: this one is not decoded a second time.
    final = PDF.replace(b'name="a.pdf"', b"name*=utf-8''%3D%3Futf-8%3Fq%3Fb%3F%3D.pdf")
    raw = (
        HEAD + b"Content-Type: multipart/mixed; boundary=b\n\n--b\n" + _part("plain", "body")
        + b"--b--\n\n--b\n" + late + b"--b\n" + final + b"--b--\n"
    )
    parsed = parse_eml_bytes(raw, source="m.eml")
    assert parsed.text_body.strip() == "body"
    assert [normalize("NFC", part.filename) for part in parsed.attachment_parts] == [
        "caf\u00e9 \u00e9.pdf", "=_utf-8_q_b_=.pdf",
    ]


MIXED = HEAD + b"Content-Type: multipart/mixed; boundary=b\n\n"
RTF = b"--b\nContent-Type: application/rtf\n\n{x}\n"
ONLY_A_BYTE_ORDER_MARK = (
    b"--b\nContent-Type: image/png; charset=utf-16\nContent-Transfer-Encoding: base64\n\n//4=\n"
)
INSTALLED_AND_OTHERS = ["installed", *RELEASES]


def _late(before: bytes, *parts: bytes) -> bytes:
    """``parts`` after the closing boundary, the first one after a second closing one."""
    return MIXED + before + b"--b--\n\n--b--\n" + b"--b\n".join(parts) + b"--b--\n"


def _converted(tmp_path: Path, raw: bytes) -> tuple[str, dict[str, bytes]]:
    """The body as Markdown, and the saved attachments."""
    source = tmp_path / "m.eml"
    source.write_bytes(raw)
    result = convert_to_bundle(source, bundle_root=tmp_path / "out", source_handling="copy")
    assert result.success, result.error
    folder = tmp_path / "out" / "m"
    markdown = (folder / "message.md").read_text(encoding="utf-8").split("\n---\n", 1)[1].strip()
    return markdown, {path.name: path.read_bytes() for path in folder.rglob("attachments/*")}


# Mails with the body and another part that holds its normalized form and is not body text.
WITH_THE_NORMALIZED_FORM = {
    "refused name label": lambda other, body: (
        MIXED + b"--b\n" + other.replace(b"text/html;", b"text/html; name*=undefined''a.html;", 1)
        + b"--b\n" + body + b"--b--\n"
    ),
    "name": lambda other, body: (
        MIXED + b"--b\n" + other.replace(b"text/html;", b"text/html; name=a.html;", 1) + b"--b\n" + body + b"--b--\n"
    ),
    "Content-ID": lambda other, body: (
        MIXED + b"--b\nContent-ID: <x@example.com>\n" + other.replace(b"text/html;", b"text/x-html;", 1)
        + b"--b\n" + body + b"--b--\n"
    ),
    "rtf": lambda other, body: (
        MIXED + b"--b\n" + other.replace(b"text/html;", b"application/rtf;", 1) + b"--b\n" + body + b"--b--\n"
    ),
    "name, body after the close": lambda other, body: (
        MIXED + b"--b\n" + other.replace(b"text/html;", b"text/html; name=a.html;", 1)
        + b"--b--\n--b\n" + body + b"--b--\n"
    ),
    "after the close": lambda other, body: _late(b"--b\n" + PDF, other, body),
    "after the close, rtf": lambda other, body: _late(RTF, other, body),
    "after the close, byte order mark": lambda other, body: _late(ONLY_A_BYTE_ORDER_MARK, other, body),
    "unterminated boundary clash": lambda other, body: (
        MIXED + b"--b\nContent-Disposition: attachment; filename=a.html\n"
        + other + INNER_CLOSES + body.rstrip()
    ),
}


@pytest.mark.parametrize("release", INSTALLED_AND_OTHERS)
@pytest.mark.parametrize("place", WITH_THE_NORMALIZED_FORM)
@pytest.mark.parametrize("row", HIDDEN_OR_SHOWN)
def test_a_part_with_the_normalized_text_does_not_replace_the_body(tmp_path, another_release, release, place, row):
    body, shown = HIDDEN_OR_SHOWN[row]
    page = _html(body)
    raw = WITH_THE_NORMALIZED_FORM[place](_part("html", normalize("NFC", page)), _part("html", page))
    another_release(release)
    markdown, _ = _converted(tmp_path, raw)
    assert "TOP" in markdown
    assert ("SAMPLE" in markdown) is shown
    assert (parse_eml_bytes(raw, source="m.eml").html_body or "").strip() == page


FIRST_WITH_CONTENT_ID = b"Content-Type: application/plain\nContent-ID: <x@example.com>\n\nFIRST\n"
INNER_CLOSES = b'--b\nContent-Type: multipart/mixed; boundary="b--"\n\n--b--\n'
TWO_TEXTS = {
    "Content-ID": MIXED + b"--b\n" + FIRST_WITH_CONTENT_ID + b"--b\n" + _part("plain", "SECOND") + b"--b--\n",
    "attached": (
        MIXED + b"--b\n" + _part("plain", "outer") + b"--b\nContent-Type: message/rfc822\n\n"
        + MIXED.replace(b"boundary=b", b"boundary=c") + b"--c\n" + FIRST_WITH_CONTENT_ID
        + b"--c\n" + _part("plain", "SECOND") + b"--c--\n--b--\n"
    ),
    "multipart/plain": (
        MIXED + b"--b\n" + FIRST_WITH_CONTENT_ID.replace(b"application", b"multipart")
        + b"--b\n" + _part("plain", "SECOND") + b"--b--\n"
    ),
    "after the close": (
        MIXED + b"--b\n" + FIRST_WITH_CONTENT_ID + b"--b--\n--b\n" + _part("plain", "SECOND") + b"--b--\n"
    ),
    "inner boundary closes": (
        MIXED + b"--b\n" + FIRST_WITH_CONTENT_ID + INNER_CLOSES + _part("plain", "SECOND") + b"--b----\n--b--\n"
    ),
}


@pytest.mark.parametrize("release", INSTALLED_AND_OTHERS)
@pytest.mark.parametrize("row", TWO_TEXTS)
def test_every_text_mail_parser_reads_as_body_is_shown(tmp_path, another_release, release, row):
    another_release(release)
    markdown, saved = _converted(tmp_path, TWO_TEXTS[row])
    assert 0 <= markdown.find("FIRST") < markdown.find("SECOND")
    assert saved.keys() <= {"forwarded-message.eml", "t.eml"}


@pytest.mark.parametrize("release", INSTALLED_AND_OTHERS)
@pytest.mark.parametrize("before", [RTF, ONLY_A_BYTE_ORDER_MARK, b"--b\n" + PDF], ids=["rtf", "byte order mark", "pdf"])
def test_text_after_an_inner_boundary_that_closes_the_outer_one_is_shown(tmp_path, another_release, release, before):
    text = CHANGED_TEXTS["grave accents"]
    raw = MIXED + before + INNER_CLOSES + _part("plain", f"LATE {text}") + b"--b\n" + _part("plain", "x") + b"--b--\n"
    another_release(release)
    markdown, saved = _converted(tmp_path, raw)
    assert markdown.startswith(f"LATE {text}")
    assert len(saved) == 1


NORMALIZED = normalize("NFC", CHANGED_TEXTS["grave accents"])
AS_SENT = CHANGED_TEXTS["grave accents"]


@pytest.mark.parametrize("release", INSTALLED_AND_OTHERS)
@pytest.mark.parametrize("texts", [(NORMALIZED, AS_SENT), (AS_SENT, NORMALIZED), (AS_SENT, NORMALIZED, AS_SENT)])
@pytest.mark.parametrize("kind", ["markdown", "plain"])
def test_texts_with_one_normalized_form_keep_their_order(tmp_path, another_release, release, texts, kind):
    another_release(release)
    alias = [b"--b\n" + _part(kind, text).replace(b"utf-8", b"utf8") for text in texts]
    for before in (b"", RTF):
        markdown = _markdown(tmp_path, MIXED + before + b"".join(alias) + b"--b--\n")
        assert [line for line in markdown.splitlines() if line] == list(texts)


@pytest.mark.parametrize("release", INSTALLED_AND_OTHERS)
@pytest.mark.parametrize("before", [RTF, b"--b\n" + PDF], ids=["rtf", "pdf"])
def test_the_texts_of_two_epilogues_keep_their_order(tmp_path, another_release, release, before):
    def late(boundary: bytes, text: str) -> bytes:
        return INNER_CLOSES.replace(b"b--", boundary + b"--").replace(b"--b\n", b"--" + boundary + b"\n") + _part(
            "plain", text,
        ) + b"--" + boundary + b"----\n--" + boundary + b"--\n"

    nested = b"--b\nContent-Type: multipart/mixed; boundary=m\n\n" + late(b"m", f"one {AS_SENT}")
    another_release(release)
    markdown, _ = _converted(tmp_path, MIXED + before + nested + late(b"b", f"one {NORMALIZED}"))
    assert [line for line in markdown.splitlines() if line] == [f"one {AS_SENT}", f"one {NORMALIZED}"]


UNUSUAL_TEXTS = {
    "digest": lambda label: (
        HEAD + b"Content-Type: multipart/digest; boundary=b\n\n--b\n" + label.replace(b"@", b"text/plain") + b"--b--\n"
    ),
    "markdown": lambda label: HEAD + label.replace(b"@", b"text/markdown"),
    "json": lambda label: HEAD + label.replace(b"@", b"application/json"),
}


@pytest.mark.parametrize("rewritten", [False, True])
@pytest.mark.parametrize("release", INSTALLED_AND_OTHERS)
@pytest.mark.parametrize("charset", ["punycode", "utf8", "x-unknown"])
@pytest.mark.parametrize("row", UNUSUAL_TEXTS)
def test_unusual_text_is_not_lost(tmp_path, monkeypatch, another_release, row, charset, release, rewritten):
    """Also when mail-parser decodes it to another text than dead-letter does."""
    data = base64.encodebytes(b"SAMPLE text")
    label = f"Content-Type: @; charset={charset}\nContent-Transfer-Encoding: base64\n\n".encode()
    if rewritten:
        monkeypatch.setattr(mailparser.MailParser, "_decode_body_payload", lambda self, *args: "another reading")
    another_release(release)
    markdown, saved = _converted(tmp_path, UNUSUAL_TEXTS[row](label + data))
    assert "SAMPLE text" in markdown
    assert set(saved) <= {"attachment-1.json"}  # A part that is not text/* is saved as well.


@pytest.mark.parametrize("release", INSTALLED_AND_OTHERS)
@pytest.mark.parametrize(("encoding", "text"), [
    ("8bit", "a +AGA- b"),  # mail-parser does not decode text that is ASCII as sent.
    ("base64", "a +2AA- b"),  # In UTF-7 this is half of a surrogate pair, which is no text.
])
def test_text_labelled_utf_7_is_read_as_mail_parser_reads_it(tmp_path, another_release, release, encoding, text):
    another_release(release)
    late = _part("markdown", CHANGED_TEXTS["grave accents"])  # It makes a second reading necessary.
    part = _part("markdown", text, encoding).replace(b"utf-8", b"utf-7")
    for raw in (HEAD + part, MIXED + b"--b\n" + part + b"--b\n" + late + b"--b--\n"):
        assert _markdown(tmp_path, raw).startswith(f"\n{text}")


@pytest.mark.parametrize("release", RELEASES)
def test_parts_are_found_without_mail_parsers_own_records(tmp_path, monkeypatch, another_release, release):
    """The records are not public, so another release can drop them."""
    def read(raw, message):
        parsed = read_with_mailparser(raw, message)
        assert parsed.mime_tree
        del parsed._tree_records
        return parsed

    monkeypatch.setattr("dead_letter.core.mime.read_with_mailparser", read)
    another_release(release)
    page = _html(HIDDEN_OR_SHOWN["no declaration end, hidden"][0])
    other = _part("html", normalize("NFC", page))
    for place in ("name", "after the close"):
        reading = parse_eml_bytes(WITH_THE_NORMALIZED_FORM[place](other, _part("html", page)), source="m.eml")
        assert (reading.html_body or "").strip() == page
    for row in ("Content-ID", "after the close", "inner boundary closes"):
        reading = parse_eml_bytes(TWO_TEXTS[row], source="m.eml")
        assert reading.text_body.split() == ["FIRST", "SECOND"]
    clash_as_sent = TWO_TEXTS["inner boundary closes"].replace(b"SECOND", AS_SENT.encode())
    reading = parse_eml_bytes(clash_as_sent, source="m.eml")
    assert reading.text_body.split() == ["FIRST", AS_SENT]
    assert "`" not in reading.text_body
    reading = parse_eml_bytes(_inner_boundary_closes("plain", AS_SENT), source="m.eml")
    assert reading.text_body.strip() == AS_SENT
    assert "`" not in reading.text_body
    # A nested close-clash followed by a root continuation keeps both texts in order.
    mixed = (
        MIXED
        + b"--b\nContent-Type: multipart/mixed; boundary=m\n\n"
        + INNER_CLOSES.replace(b"--b", b"--m").replace(b'"b--"', b'"m--"')
        + _part("plain", AS_SENT)
        + b"--m----\n--m--\n--b--\n--b\n"
        + _part("plain", "ROOT")
        + b"--b--\n"
    )
    reading = parse_eml_bytes(mixed, source="m.eml")
    assert reading.text_body.split() == [AS_SENT, "ROOT"]
    assert "`" not in reading.text_body
    # Even if a recovered part cannot be rebuilt, matched structural body parts stay intact.
    monkeypatch.setattr("dead_letter.core.mime._close_clash_subtrees", lambda *_: {})
    reading = parse_eml_bytes(clash_as_sent, source="m.eml")
    assert reading.text_body.strip() == "FIRST"
    assert "`" not in reading.text_body


@pytest.mark.parametrize("release", INSTALLED_AND_OTHERS)
@pytest.mark.parametrize("fits", [True, False])
def test_text_of_a_late_multipart_with_a_long_type_is_as_sent(tmp_path, another_release, release, fits):
    """Its boundary does not fit the header limits, so its text comes from mail-parser's reading."""
    many = "" if fits else "".join(f"; a{index}=1" for index in range(60))
    # A non-ASCII boundary cannot be restored.
    for boundary in ("c", "\u00e9"):
        inner = (
            f'Content-Type: multipart/alternative{many}; boundary="{boundary}"\n\n--{boundary}\n'.encode()
            + _part("plain", AS_SENT) + f"--{boundary}--\n".encode()
        )
        another_release(release)
        raw = MIXED + b"--b\n" + PDF + b"--b--\n--b\n" + inner + b"--b--\n"
        # The attached message takes the text from the entities, not from mail-parser's list.
        for mail in (raw, raw.replace(PDF, b"Content-Type: message/rfc822\n\nSubject: x\n\ny\n", 1)):
            text = parse_eml_bytes(mail, source="m.eml").text_body
            assert AS_SENT in text
            assert "`" not in text


@pytest.mark.parametrize("release", INSTALLED_AND_OTHERS)
@pytest.mark.parametrize("header", ["Content-Disposition: attachment; filename={}", "Content-Type: application/pdf; name={}"])
@pytest.mark.parametrize("name", [f"invoice{GREEK_SEMICOLON}.pdf", f"{GREEK_SEMICOLON}x.pdf", f"a{KELVIN}.pdf"])
def test_an_unquoted_late_name_is_the_same_as_before_the_close(tmp_path, another_release, release, header, name):
    another_release(release)
    part = f"--b\n{header.format(name)}\n\nx\n".encode()
    if b"Content-Type" not in part:
        part = part.replace(b"--b\n", b"--b\nContent-Type: application/pdf\n")
    body = MIXED + b"--b\n" + _part("plain", "body")
    for raw in (body + part + b"--b--\n", body + b"--b--\n" + part + b"--b--\n"):
        parsed = parse_eml_bytes(raw, source="m.eml")
        assert parsed.attachments == [name]


def test_no_long_text_is_normalized(tmp_path, monkeypatch):
    """Normalizing a run of combining marks takes quadratic time on some Python versions."""
    lengths = []

    def record(form, text):
        lengths.append(len(text))
        return normalize(form, text)

    monkeypatch.setattr("dead_letter.core.mime.normalize", record)
    marks = "a" + "\u0301\u0323" * 4000
    image = b"--b\nContent-Type: image/png\nContent-ID: <%s>\n\nx\n"
    raw = (
        MIXED + RTF + b"--b\n" + _part("plain", marks) + b"--b\n" + _part("markdown", marks)
        + image % marks.encode() + image % "e\u0301@example.com".encode()
        + b"--b--\n--b\n" + _part("plain", marks) + b"--b--\n"
    )
    assert parse_eml_bytes(raw, source="m.eml").text_body.count(marks) == 2
    assert lengths
    assert max(lengths) <= 2000


def test_a_content_id_in_the_normalized_form_is_kept():
    """Two IDs with one normalized form: the image that declares this form is still found."""
    ids = ["\u00e9@example.com", "e\u0301@example.com"]
    images = "".join(f"--b\nContent-Type: image/png\nContent-ID: <{cid}>\n\nx\n" for cid in ids).encode()
    raw = MIXED + b"--b\n" + _part("html", "<p>TOP</p>") + images + b"--b--\n"
    assert ids[0] in parse_eml_bytes(raw, source="m.eml").inline_cid_to_filename


def _nested_parts(depth: int) -> bytes:
    start = b"".join(b"Content-Type: multipart/mixed; boundary=x%d\n\n--x%d\n" % (n, n) for n in range(depth))
    end = b"".join(b"--x%d--\n" % n for n in reversed(range(depth)))
    return start + _part("plain", "line of text\n" * (100 * depth)) + end


@pytest.mark.parametrize("late", [
    b"Content-Type: text/plain" + b"".join(b"; a%d=1" % n for n in range(128_000)) + b"\n\ntext\n",
    _nested_parts(400),
], ids=["parameters", "nested multiparts"])
def test_text_after_the_close_is_read_within_mail_parsers_limits(late):
    """After a second closing boundary mail-parser reads no part, so nothing else may parse it either."""
    raw = _late(RTF, late)
    elapsed = []
    for _ in range(3):
        started = time.process_time()
        parse_eml_bytes(raw, source="m.eml")
        elapsed.append(time.process_time() - started)
    assert min(elapsed) < 0.5


@pytest.mark.parametrize("release", INSTALLED_AND_OTHERS)
def test_late_attachment_keeps_declared_name_when_message_has_no_body(another_release, release):
    """Without body text the first reading is kept, so late attachment names still read the part."""
    another_release(release)
    raw = (
        MIXED + b"--b\n" + PDF + b"--b--\n"
        b"--b\nContent-Type: application/pdf\nContent-Disposition: attachment; filename="
        + "invoice\u037e.pdf".encode() + b"\n\ny\n--b--\n"
    )
    assert parse_eml_bytes(raw, source="m.eml").attachments == ["a.pdf", "invoice\u037e.pdf"]


@pytest.mark.parametrize("label", ["punycode", "-PUNYCODE", "puny_code"])
def test_decoded_as_sent_never_invokes_punycode_codec(monkeypatch, label):
    """Direct body decoding refuses punycode even if an older mail-parser release kept that label."""
    import encodings.punycode

    from dead_letter.core.mime import _decoded_as_sent, _with_texts_as_sent

    def fail(*_args, **_kwargs):
        raise AssertionError("punycode codec must not be invoked")

    monkeypatch.setattr(encodings.punycode, "punycode_decode", fail)
    payload = b"a" * 40_000
    raw = (
        HEAD + f"Content-Type: text/markdown; charset={label}\n"
        "Content-Transfer-Encoding: base64\n\n".encode()
        + base64.b64encode(payload)
    )
    parsed = mailparser.parse_from_bytes(raw)
    part = parsed.message
    assert part is not None
    assert _decoded_as_sent(part, payload, label) == payload.decode("utf-8")
    # Simulate an older mail-parser release whose mime_tree retained the raw punycode label.
    tree = [dict(entry, charset=label) for entry in parsed.mime_tree]
    monkeypatch.setattr(type(parsed), "mime_tree", property(lambda self: tree))
    result = _with_texts_as_sent(parsed)
    assert result is not None
    assert result.text_not_managed == [payload.decode("utf-8")]

