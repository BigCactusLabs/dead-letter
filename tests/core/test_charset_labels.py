"""Text labelled with a codec that no mail uses is readable, and long headers take linear time."""

import base64
import codecs
import encodings.punycode
import re
import subprocess
import sys
import textwrap
from email import policy
from email.message import Message
from email.parser import BytesParser
from email.policy import EmailPolicy
from pathlib import Path
from urllib.parse import quote

import mailparser
import pytest
import yaml

from dead_letter.core import ConvertOptions, convert, convert_bytes, mime
from dead_letter.core._pipeline import convert_to_bundle_with_diagnostics
from dead_letter.core.charset_labels import (
    MAIL_POLICY,
    bounded_header,
    bounded_header_count,
    bounding,
    decode_labelled,
    encode_labelled,
    is_not_charset,
)
from dead_letter.core.header_parser import parse_subject
from dead_letter.core.mbox_import import _first_header_values, convert_mbox
from dead_letter.core.mime import parse_eml_bytes

_DEFECT = "header field(s) are too long to be read in full"
_LONG = "y" * 2_000


def _surfaces(label: str) -> dict[str, bytes]:
    """One message for each place a sender can put a label, all with the text "réunion-42"."""
    text = "r=C3=A9union-42"
    word = f"=?{label}?q?{text}?="
    head = "From: a@example.com\r\nMIME-Version: 1.0\r\n"
    pdf = head + "Subject: s\r\nContent-Type: application/pdf"
    pct = text.replace("=", "%")
    nested = f"Subject: {word}\r\nContent-Type: application/pdf; name*={label}''{pct}\r\n\r\nx"
    ics = f"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nSUMMARY:{text}\r\nDTSTART:20240101T100000Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    encoded = "\r\nContent-Transfer-Encoding: quoted-printable\r\n\r\n"
    messages = {
        "subject": f"{head}Subject: {word}\r\n\r\nx",
        "subject_language": f"{head}Subject: =?{label}*en?q?{text}?=\r\n\r\nx",
        "addresses": f"MIME-Version: 1.0\r\nFrom: {word} <a@example.com>\r\nTo: {word} <b@example.com>\r\nCc: {word} <c@example.com>\r\n\r\nx",
        "other_header": f"{head}X-Note: {word}\r\n\r\nx",
        "plain_body": f"{head}Content-Type: text/plain; charset={label}{encoded}{text}",
        "html_body": f"{head}Content-Type: text/html; charset=\"{label}\"{encoded}<p>{text}</p>",
        "calendar": f"{head}Content-Type: text/calendar; charset={label}{encoded}{ics}",
        "name_word": f'{pdf}; name="{word}"\r\n\r\nx',
        "name_bare_word": f"{pdf}\r\nContent-Disposition: attachment; filename={word}\r\n\r\nx",
        "name_extended": f"{pdf}\r\nContent-Disposition: attachment; filename*={label}''{pct}\r\n\r\nx",
        "name_sections": f"{pdf}\r\nContent-Disposition: attachment; filename*0*={label}''{pct};\r\n filename*1*=%2Epdf\r\n\r\nx",
        "name_first_section_plain": f"{pdf}\r\nContent-Disposition: attachment; filename*0={label}''{pct};\r\n filename*1*=%2Epdf\r\n\r\nx",
        "attached_message": f"{head}Content-Type: message/rfc822\r\n\r\nContent-Type: message/rfc822\r\n\r\n{nested}",
        "report": f"{head}Content-Type: multipart/report; report-type=delivery-status; boundary=b\r\n\r\n--b\r\n"
        f"Content-Type: text/plain; charset={label}{encoded}{text}\r\n--b\r\n"
        f"Content-Type: message/delivery-status\r\n\r\nReporting-MTA: dns; x\r\n\r\nDiagnostic-Code: smtp; {word}\r\n--b\r\n"
        f"Content-Type: text/rfc822-headers\r\n\r\nSubject: {word}\r\n--b--\r\n",
    }
    return {surface: message.encode() for surface, message in messages.items()}


def _converted(tmp_path: Path, raw: bytes, folder: str):
    source = tmp_path / folder / "mail.eml"
    source.parent.mkdir()
    source.write_bytes(raw)
    result, diagnostics = convert_to_bundle_with_diagnostics(
        source, bundle_root=tmp_path / folder / "out", source_handling="copy",
        options=ConvertOptions(include_all_headers=True),
    )
    assert result.success, result.error
    assert result.markdown is not None and result.source_artifact is not None
    assert source.read_bytes() == result.source_artifact.read_bytes() == raw
    _, front, body = result.markdown.read_text(encoding="utf-8").split("---\n", 2)
    front = yaml.safe_load(front)
    # These two are shown as sent, with the label.
    for header in ("Content-Type", "Content-Disposition"):
        front["headers"].pop(header, None)
    return front, body, {path.name: path.read_bytes() for path in result.attachments}, diagnostics


@pytest.fixture
def decoded_lengths(monkeypatch) -> list[int]:
    """The length of each text given to Python's punycode decoder."""
    lengths: list[int] = []
    decode = encodings.punycode.punycode_decode
    monkeypatch.setattr(
        encodings.punycode, "punycode_decode", lambda *args: lengths.append(len(args[0])) or decode(*args)
    )
    return lengths


def _with_attachment(boundary: str, content_type: str, disposition: str = "attachment; filename=x.pdf") -> bytes:
    return (
        f"From: a@example.com\r\nSubject: s\r\nContent-Type: {content_type}\r\n\r\n"
        f"--{boundary}\r\nContent-Type: text/plain\r\n\r\nBODYTEXT\r\n"
        f"--{boundary}\r\nContent-Type: application/pdf\r\nContent-Disposition: {disposition}\r\n\r\nPDF\r\n--{boundary}--\r\n"
    ).encode()


def _reference(surface: str) -> str:
    """A label that reads like an unusable one; an unknown one does not make an RFC 2231 name UTF-8."""
    return "utf-8" if surface.startswith("name_") or surface == "attached_message" else "x-unknown"


@pytest.mark.parametrize("label", ["punycode", "-PUNYCODE", "idna", "undefined"])
@pytest.mark.parametrize("surface", list(_surfaces("x")))
def test_unusable_label_in_every_place(tmp_path, surface, label):
    front, body, files, diagnostics = _converted(tmp_path, _surfaces(label)[surface], "labelled")
    reference = _reference(surface)
    expected = _converted(tmp_path, _surfaces(reference)[surface], "reference")[:3]
    # Header fields, a delivery report and an attached message are shown or written with their label.
    assert repr((front, body, files)).replace(label, reference) == repr(expected)
    if surface in ("addresses", "other_header"):
        # The email package decodes these itself and keeps the word.
        assert str(front["headers"]).count(f"=?{label}?q?r=C3=A9union-42?=") == (3 if surface == "addresses" else 1)
    elif surface == "attached_message":
        assert "réunion-42" in files
    elif surface != "name_first_section_plain":
        assert "réunion-42" in str(front) + body
    assert _DEFECT not in str(diagnostics)


@pytest.mark.parametrize("padding", ["", "," + _LONG])
@pytest.mark.parametrize("surface", ["subject", "addresses", "name_word", "name_extended", "calendar"])
def test_unusable_label_in_an_mbox_record(tmp_path, surface, padding):
    outputs = []
    reference = _reference(surface)
    for label in ("punycode", reference):
        archive = tmp_path / label / "mail.mbox"
        archive.parent.mkdir()
        word = f"=?{label}?q?caf=C3=A9?="
        raw = f"X-Gmail-Labels: {word}{padding}\r\n".encode() + _surfaces(label)[surface]
        archive.write_bytes(b"From a@example.com Mon Jan  1 10:00:00 2024\r\n" + raw + b"\r\n")
        results = list(convert_mbox(archive, output=tmp_path / label / "out"))
        assert [result.success for result in results] == [True]
        text = results[0].output.read_text(encoding="utf-8")
        if label == "punycode":
            assert ("café" if padding else word) in text
        text = text.replace(word, "café").replace(label, reference)
        outputs.append(re.sub(r"[0-9a-f]{64}|(?m:^.*(sha|byte|source|offset).*$)", "", text))
    assert outputs[0] == outputs[1]


@pytest.mark.parametrize("padding", ["", _LONG])
def test_unusable_label_in_convert_bytes(padding):
    raw = _surfaces("punycode")["subject"].replace(b"-42?=", b"-42?= =?idna?b?!!?= " + padding.encode())
    out = convert_bytes(raw, source_name="mail.eml")
    assert out.success, out.error
    # A malformed word is kept as sent, also in a long subject.
    assert out.metadata["subject"] == f"réunion-42 =?idna?b?!!?= {padding}".strip()
    assert (_DEFECT in str(out.diagnostics)) == bool(padding)


_COST_SCRIPT = textwrap.dedent("""\
    import base64
    import sys
    import tempfile
    from pathlib import Path

    from dead_letter.core import ConvertOptions, convert
    from dead_letter.core.mbox import MboxLimits
    from dead_letter.core.mbox_import import convert_mbox

    surface = sys.argv[1]
    size = 6_000_000 if surface in ('plain_body', 'html_body', 'calendar') else 3_000_000
    text = 'a' * size
    word = '=?punycode?q?' + text + '?='
    encoded = '\\r\\nContent-Transfer-Encoding: base64\\r\\n\\r\\n' + base64.b64encode(text.encode()).decode()
    pdf = 'Content-Type: application/pdf'
    many = ';' * 200_000
    words = '=?utf-8?q?a?= ' * 80_000
    part = 'Content-Type: multipart/mixed; boundary=b\\r\\n\\r\\n--b\\r\\n'
    epilogue = part + '\\r\\nx\\r\\n--b--\\r\\n--b\\r\\n'
    disposition = pdf + '\\r\\nContent-Disposition: attachment; filename'
    raw = {
        'subject': 'Subject: ' + word + '\\r\\n\\r\\nx',
        'subject_language': 'Subject: ' + word.replace('punycode', 'punycode*en') + '\\r\\n\\r\\nx',
        'to': 'To: ' + word + ' <b@example.com>\\r\\n\\r\\nx',
        'other_header': 'X-Note: ' + word + '\\r\\n\\r\\nx',
        'plain_body': 'Content-Type: text/plain; charset=punycode' + encoded,
        'html_body': 'Content-Type: text/html; charset=punycode' + encoded,
        'calendar': 'Content-Type: text/calendar; charset=punycode' + encoded,
        'name_word': pdf + '; name="' + word + '"\\r\\n\\r\\nx',
        'name_extended': disposition + "*=punycode''" + text + '\\r\\n\\r\\nx',
        'name_sections': disposition + "*0*=punycode''" + text + '; filename*1*=b\\r\\n\\r\\nx',
        'name_literal': disposition + "*=utf-8''%3D%3Fpunycode%3Fq%3F" + text + '%3F%3D\\r\\n\\r\\nx',
        'boundary': 'Content-Type: multipart/mixed; boundary="' + word + '"\\r\\n\\r\\n--' + word + '\\r\\n\\r\\nx',
        'attached_subject': 'Content-Type: message/rfc822\\r\\n\\r\\nSubject: ' + word + '\\r\\n\\r\\nx',
        'mbox_labels': 'X-Gmail-Labels: ' + word + '\\r\\n\\r\\nx',
        'type_parameters': 'Content-Type: text/plain' + many + '\\r\\n\\r\\nx',
        'disposition_parameters': pdf + '\\r\\nContent-Disposition: attachment' + many + '\\r\\n\\r\\nx',
        'part_parameters': 'Content-Type: multipart/mixed; boundary=b\\r\\n\\r\\n--b\\r\\n' + pdf + many
        + '\\r\\nContent-Disposition: attachment' + many + '\\r\\n\\r\\nx\\r\\n--b--',
        'type_comments': 'Content-Type: text/plain ' + '(' * 1_000_000 + '\\r\\n\\r\\nx',
        'epilogue_type_parameters': epilogue + pdf + many + '\\r\\n\\r\\nx\\r\\n--b--',
        'epilogue_disposition_parameters': epilogue + pdf + '\\r\\nContent-Disposition: attachment' + many
        + '\\r\\n\\r\\nx\\r\\n--b--',
        'words_subject': 'Subject: ' + words + '\\r\\n\\r\\nx',
        'words_attached_subject': 'Content-Type: message/rfc822\\r\\n\\r\\nSubject: ' + words + '\\r\\n\\r\\nx',
        'words_name': pdf + '; name="' + words + '"\\r\\n\\r\\nx',
        'words_filename': disposition + '="' + words + '"\\r\\n\\r\\nx',
        'words_content_id': 'Content-ID: ' + words + '\\r\\n\\r\\nx',
        'words_part_content_id': part + 'Content-Type: image/png\\r\\nContent-ID: ' + words + '\\r\\n\\r\\nx\\r\\n--b--',
        'plain_attached_subject': 'Content-Type: message/rfc822\\r\\n\\r\\nSubject: ' + 'a ' * 700_000 + '\\r\\n\\r\\nx',
        'plain_content_id': 'Content-ID: ' + 'a ' * 700_000 + '\\r\\n\\r\\nx',
        'plain_part_content_id': part + 'Content-Type: image/png\\r\\nContent-ID: ' + 'a ' * 700_000
        + '\\r\\n\\r\\nx\\r\\n--b--',
    }[surface].encode()
    with tempfile.TemporaryDirectory() as folder:
        source = Path(folder) / 'mail.eml'
        options = ConvertOptions(include_all_headers=True)
        if surface == 'mbox_labels':
            source = source.with_suffix('.mbox')
            source.write_bytes(b'From a@example.com Mon Jan  1 10:00:00 2024\\r\\n' + raw + b'\\r\\n')
            limits = MboxLimits(max_line_bytes=8_000_000)
            results = list(convert_mbox(source, output=Path(folder) / 'out', options=options, limits=limits))
        else:
            source.write_bytes(raw)
            results = [convert(source, output=Path(folder) / 'out', options=options)]
        assert [result.success for result in results] == [True], results
    print(surface + ': done', flush=True)
""")


@pytest.mark.parametrize("surface", [
    "subject", "subject_language", "to", "other_header", "plain_body", "html_body", "calendar",
    "name_word", "name_extended", "name_sections", "name_literal", "boundary", "attached_subject", "mbox_labels",
    "type_parameters", "disposition_parameters", "part_parameters", "type_comments",
    "epilogue_type_parameters", "epilogue_disposition_parameters",
    "words_subject", "words_attached_subject", "words_name", "words_filename", "words_content_id",
    "words_part_content_id", "plain_attached_subject", "plain_content_id", "plain_part_content_id",
])
def test_labelled_text_cost_in_killable_process(surface):
    # Python's punycode decoder needs time that grows with the square of the text, and
    # the email package time that grows with the square of the parameters or the words.
    result = subprocess.run(
        [sys.executable, "-c", _COST_SCRIPT, surface],
        capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 0, (result.stdout + result.stderr)[-2000:]
    assert surface + ": done" in result.stdout


@pytest.mark.parametrize("label", [
    "punycode", "PunyCode", " punycode", "-punycode", "puny\u00e9code", "idna", "IDNA", "undefined",
])
def test_label_is_judged_by_the_codec_it_names(label):
    assert is_not_charset(label)
    assert decode_labelled("é-1".encode(), label) == "é-1"
    assert encode_labelled("é-1", label) == "é-1".encode()


@pytest.mark.parametrize("label", ["utf-8", "x-unknown", "hex", "", "utf-7", "punycode2", "a\x00b", "idna."])
def test_other_labels_are_not_changed(label):
    assert not is_not_charset(label)
    value = f"=?{label}?q?abc?= {_LONG}"
    assert bounded_header("Subject", value) is value


@pytest.mark.parametrize("value", [
    "attachment; filename=\"punycode's guide.pdf\"",
    "attachment; filename=\"a; charset=punycode\"",
    "attachment; filename*0=\"All of punycode's \"; filename*1=\"rules.pdf\"",
    "attachment; filename*=utf-8''undefined%20idna.pdf",
    "text/plain; charset=utf-8; name=\"undefined\"",
    "text/plain; charset=x-unknown; name*=x-unknown'en'a%20b",
    "text/plain; name=idna''a; title*0=punycode''b; title*1=c",
    "attachment; filename*0*=puny; filename*1*=code''ab-c",
    "attachment; filename*0*=%70uny; filename*1*=code''ab-c",
    "attachment; filename*=(x)punycode''ab-c",
    "attachment; filename*=\"puny\\code''ab-c\"",
    "attachment; filename*0=\"punycode\"''ab-c; filename*1*=d",
    "attachment; filename*0=\"=?puny\"; filename*1=\"code?q?ab-c?=\"",
    "attachment; charset*0=puny; charset*1=code",
])
def test_parameters_within_the_limits_are_read_as_sent(value):
    for header in ("Content-Type", "Content-Disposition"):
        assert bounded_header(header, value) is value
        raw = f"{header}: {value}\r\n\r\n".encode()
        message = BytesParser(policy=MAIL_POLICY).parsebytes(raw)
        try:
            expected = str(BytesParser(policy=policy.default).parsebytes(raw)[header])
        except (LookupError, ValueError):
            expected = value
        assert str(message[header]) == expected


@pytest.mark.parametrize("header", ["Content-Type", "Content-Disposition", "X-Note"])
def test_length_limit(header):
    value = "=?idna?q?a?=; name=n" if header == "X-Note" else "a/b; name=n"
    value = value.replace(";", "; x=" + "y" * (1_996 - len(value)) + ";")
    assert len(value) == 2_000
    assert bounded_header(header, value) is value
    value = value.replace("y;", "yy;")
    expected = value.replace("idna", "utf-8") if header == "X-Note" else value.removesuffix("; name=n")
    assert bounded_header(header, value) == expected


@pytest.mark.parametrize("header", ["Content-Type", "Content-Disposition", "X-Note"])
@pytest.mark.parametrize("parameter", ["", " a=b", ' a=";"', " a=\"\\\";\""])
def test_parameter_limit(header, parameter):
    # A ";" in a quoted string counts too.
    count = 1 + parameter.count(";")
    value = "a/b" + f";{parameter}" * (50 // count)
    assert value.count(";") == 50
    assert bounded_header(header, value) is value
    over = bounded_header(header, value + "; name=n")
    assert over == (value + "; name=n" if header == "X-Note" else value)


@pytest.mark.parametrize("big", [f'x="{_LONG}"', f"x={_LONG}", 'x="' + "y;" * 60 + '"', "x*0=" + _LONG])
def test_parameters_that_fit_are_kept_after_one_that_does_not(tmp_path, big):
    value = f"multipart/mixed; {big}; boundary=b; z=1"
    assert bounded_header("Content-Type", value) == "multipart/mixed; boundary=b; z=1"
    raw = _with_attachment("b", value, f"attachment; {big}; filename=x.pdf")
    _, body, files, diagnostics = _converted(tmp_path, raw, "in")
    assert (body.strip(), files) == ("BODYTEXT", {"x.pdf": b"PDF"})
    assert f"2 {_DEFECT}" in str(diagnostics)


@pytest.mark.parametrize("label", ["punycode", "-PUNYCODE", "idna", "IDNA*en", "undefined"])
def test_only_the_label_changes_in_another_long_header(tmp_path, label):
    text = f'=?x-unknown?q?a?= =?{label}?q?caf=C3=A9?= idna "=?{label}?x?a?=" {_LONG}'
    assert bounded_header("X-Note", text) == text.replace(f"=?{label}?q?", "=?utf-8?q?")
    # A field that needs no change is read in full, so there is no warning for it.
    raw = f"Subject: s\r\nTo: =?{label}?q?caf=C3=A9?= <{_LONG}@example.com>\r\nX-Other: {_LONG}\r\n\r\nx".encode()
    front, _, _, diagnostics = _converted(tmp_path, raw, "in")
    assert front["headers"]["To"].startswith("café ")
    assert f"1 {_DEFECT}" in str(diagnostics)


@pytest.mark.parametrize("error", [LookupError, ValueError, UnicodeError])
def test_header_a_codec_refuses_is_returned_as_written(error):
    class Refusing(EmailPolicy):
        def header_fetch_parse(self, name, value):
            raise error

    message = BytesParser(policy=bounding(Refusing())).parsebytes(b"X-Note: a\r\n =?idna?q?b?=\r\n\r\n")
    assert message["X-Note"] == "a =?idna?q?b?="


def test_long_headers_are_counted_in_all_parts(tmp_path):
    note = f"X-Note: =?idna?q?a?= {_LONG}\r\n"
    long_type = f"Content-Type: text/plain; x={_LONG}\r\n\r\nx"
    inner = f"{note}Content-Type: multipart/mixed; boundary=c\r\n\r\n--c\r\n{long_type}\r\n--c--\r\n"
    raw = f"Subject: s\r\n{note}Content-Type: multipart/mixed; boundary=b\r\n\r\n"
    raw += f"--b\r\n{long_type}\r\n--b\r\nContent-Type: message/rfc822\r\n\r\n{inner}--b--\r\n"
    assert bounded_header_count(BytesParser(policy=MAIL_POLICY).parsebytes(raw.encode())) == 4
    assert f"4 {_DEFECT}" in str(_converted(tmp_path, raw.encode(), "in")[3])


@pytest.mark.parametrize(("boundary", "content_type", "disposition", "name"), [
    ("b", "boundary=b", 'filename="=?"; idna*0="?q?hi?="', "=_"),
    ("idna''foo", "boundary=\"idna''foo\"; boundary*=utf-8''foo", "filename=x.pdf", "x.pdf"),
    *(("b; charset=idna", f'{charset}; boundary="b; charset=idna"', "filename=x.pdf", "x.pdf")
      for charset in ('charset="utf-8"', "charset=utf-8", 'charset=" idna "', 'charset="a \\"b\\""')),
])
def test_text_that_looks_like_a_label_is_not_one(tmp_path, boundary, content_type, disposition, name):
    raw = _with_attachment(boundary, f"multipart/mixed; {content_type}", f"attachment; {disposition}")
    _, body, files, _ = _converted(tmp_path, raw, "in")
    assert (body.strip(), files) == ("BODYTEXT", {name: b"PDF"})


@pytest.mark.parametrize("label", ["punycode", "idna", "undefined"])
def test_label_with_a_comment_and_a_percent_sign(tmp_path, label):
    raw = _with_attachment("b", "multipart/mixed; boundary=b", f"attachment; filename*=(note){label}%''ab-c")
    _, body, files, _ = _converted(tmp_path, raw, "in")
    # Python releases differ in where the name starts.
    assert body.strip() == "BODYTEXT" and list(files.values()) == [b"PDF"]
    assert "utf-8" not in str(files)


def test_words_of_a_sender_and_an_unknown_label_are_kept(tmp_path):
    raw = b"From: <=?idna?q?=65abc@test.com>\r\nSubject: s\r\nX-Note: =?idna.?q?caf=C3=A9?=\r\n\r\nx"
    front, _, _, diagnostics = _converted(tmp_path, raw, "in")
    assert front["sender"] == front["headers"]["From"] == "=?idna?q?=65abc@test.com"
    assert front["headers"]["X-Note"] == "=?idna.?q?caf=C3=A9?="
    assert _DEFECT not in str(diagnostics)


@pytest.mark.parametrize("label", ["idna", "undefined"])
def test_extended_boundary_with_a_label_the_email_package_refuses(tmp_path, label):
    source = tmp_path / "mail.eml"
    source.write_bytes(_with_attachment("b", f"multipart/mixed; boundary*={label}''b"))
    assert not convert(source, output=tmp_path / "out").success


@pytest.mark.parametrize("label", ["punycode", "idna", "undefined"])
@pytest.mark.parametrize("level", ["outer", "nested", "attached", "attached_base64"])
@pytest.mark.parametrize(("parameter", "boundary"), [
    ('boundary="=?{}?q?xyz?="', "=?{}?q?xyz?="),
    ('boundary="x=?{}?q?xyz?=y"', "x=?{}?q?xyz?=y"),
    ('boundary="=?{}?b?eHl6?="', "=?{}?b?eHl6?="),
    ('boundary="a =?{}?q?xyz?="', "a =?{}?q?xyz?="),
    ("boundary==?{}?q?xyz?=", "=?{}?q?xyz?="),
    ('charset=utf-8;\r\n boundary="=?{}?q?xyz?=";\r\n name="=?{}?q?n?="', "=?{}?q?xyz?="),
    ("boundary*=utf-8''x%3D%3F{}%3Fq%3Fxyz%3F%3D", "x=?{}?q?xyz?="),
    ("boundary*=punycode''x%3D%3F{}%3Fq%3Fxyz%3F%3D", "x=?{}?q?xyz?="),
    ("boundary*0=\"x=?{}\";\r\n boundary*1=\"?q?xyz?=\"", "x=?{}?q?xyz?="),
])
def test_boundary_is_never_an_encoded_word(tmp_path, parameter, boundary, level, label):
    line = "--" + boundary.replace("{}", label)
    entity = (
        f"Content-Type: multipart/mixed; {parameter.replace('{}', label)}\r\n\r\n"
        f"{line}\r\nContent-Type: text/plain\r\n\r\nBODYTEXT\r\n"
        f"{line}\r\nContent-Type: application/pdf\r\nContent-Disposition: attachment; filename=x.pdf\r\n\r\nPDF\r\n{line}--\r\n"
    )
    head = "From: a@example.com\r\nSubject: s\r\nMIME-Version: 1.0\r\n"
    raw = {
        "outer": head + entity,
        "nested": f"{head}Content-Type: multipart/mixed; boundary=out\r\n\r\n--out\r\n{entity}\r\n--out--\r\n",
        "attached": f"{head}Content-Type: message/rfc822\r\n\r\n{head}{entity}",
        "attached_base64": f"{head}Content-Type: message/rfc822\r\nContent-Transfer-Encoding: base64\r\n\r\n"
        + base64.encodebytes((head + entity).encode()).decode(),
    }[level]
    _, body, files, _ = _converted(tmp_path, raw.encode(), "in")
    assert "BODYTEXT" in body and line not in body
    if level != "attached_base64":
        # The parts of a base64-encoded message are only in its own file.
        assert files["x.pdf"].strip() == b"PDF"


@pytest.mark.parametrize("label", ["punycode", "idna", "undefined"])
@pytest.mark.parametrize(("subject", "slug"), [("=?{}?b?!!?=", "forwarded-message"), ("=?{}?q?No end", "{}-q-no-end")])
def test_malformed_word_in_a_subject_is_kept_as_sent(tmp_path, subject, slug, label):
    subject = subject.replace("{}", label)
    source = tmp_path / "mail.eml"
    source.write_bytes(f"From: a@example.com\r\nSubject: {subject}\r\n\r\nx".encode())
    assert convert_bytes(source.read_bytes(), source_name=source.name).metadata["subject"] == subject
    result = convert(source, output=tmp_path / "out")
    assert label in result.output.name
    raw = f"Content-Type: message/rfc822\r\n\r\nSubject: {subject}\r\n\r\nx".encode()
    parsed = parse_eml_bytes(raw, source=Path("mail.eml"))
    assert parsed.embedded_messages[0].subject == subject
    # The same name as with a label Python does not know.
    assert parsed.attachments == [slug.replace("{}", label) + ".eml"]


@pytest.mark.parametrize("label", ["punycode", "idna", "undefined"])
@pytest.mark.parametrize("place", ["part", "part_without_tree", "epilogue"])
@pytest.mark.parametrize("header", ["Content-Disposition: attachment; filename", "X-Other: 1\r\nContent-Type: application/pdf; name"])
@pytest.mark.parametrize("value", [
    "*=utf-8''%3D%3F{}%3Fq%3Ffile%3F%3D.pdf",
    "*=utf-8''=?{}?q?file?=.pdf",
    "*0*=utf-8''%3D%3F{}%3Fq;{}*1*=%3Ffile%3F%3D.pdf",
])
def test_encoded_word_text_in_an_extended_name_is_kept(monkeypatch, value, header, place, label):
    if place == "part_without_tree":
        monkeypatch.setattr(mailparser.MailParser, "mime_tree", "")
    key = header.rpartition(" ")[2]
    value = value.replace(";{}*1", f"; {key}*1").replace("{}", label)
    declared = "" if "Content-Type" in header else "Content-Type: application/pdf\r\n"
    part = f"--b\r\n{declared}{header}{value}\r\n\r\nPDF\r\n"
    raw = "Subject: s\r\nContent-Type: multipart/mixed; boundary=b\r\n\r\n--b\r\nContent-Type: text/plain\r\n\r\nx\r\n"
    raw += f"--b--\r\n{part}--b--\r\n" if place == "epilogue" else f"{part}--b--\r\n"
    parsed = parse_eml_bytes(raw.encode(), source=Path("mail.eml"))
    assert parsed.attachments == [f"=_{label}_q_file_=.pdf"]


@pytest.mark.parametrize("label", ["foo*en", "punycode*en", "a b", "x" * 50, "a\0b"])
@pytest.mark.parametrize("boundary", ["b", "b*x"])
@pytest.mark.parametrize(("surface", "part"), [
    ("body", 'Content-Type: text/plain; charset="{}"\r\n\r\ncafé'),
    ("body", 'Content-Type: text/html; charset="{}"\r\n\r\n<p>café</p>'),
    ("calendar", 'Content-Type: text/calendar; charset="{}"\r\n\r\nBEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nSUMMARY:café\r\nDTSTART:20240101T100000Z\r\nEND:VEVENT\r\nEND:VCALENDAR'),
    ("file", 'Content-Type: text/csv; charset="{}"\r\nContent-Disposition: attachment; filename=x.txt\r\n\r\ncafé'),
    ("name", "Content-Type: application/pdf\r\nContent-Disposition: attachment; filename*={}''x.txt\r\n\r\ncafé"),
    ("name", "Content-Type: text/plain; name*={}''x.txt\r\nContent-Disposition: inline\r\n\r\ncafé"),
])
def test_charset_label_mailparser_refuses_reads_as_utf8(tmp_path, surface, part, boundary, label):
    # Only mail-parser's own message class splits at a boundary with "*", so the
    # parts then come from it, and it raises for a label that is no charset name.
    if surface == "name":
        label = label.replace(" ", "%20").replace("\0", "%00")
    forward = "Content-Type: message/rfc822\r\n\r\nSubject: inner\r\n\r\ninner"
    raw = "From: a@example.com\r\nSubject: s\r\nMIME-Version: 1.0\r\n"
    raw += f"Content-Type: multipart/mixed; boundary={boundary}\r\n\r\n"
    raw += "".join(f"--{boundary}\r\n{entity}\r\n" for entity in (forward, part.replace("{}", label))) + f"--{boundary}--\r\n"
    front, body, files, _ = _converted(tmp_path, raw.encode(), "in")
    if surface == "body":
        assert "café" in body
    elif surface == "calendar":
        assert "café" in str(front["calendar"])
    else:
        assert files["x.txt"].decode().strip() == "café"


@pytest.mark.parametrize("label", ["punycode", "idna", "undefined", "punycode-"])
@pytest.mark.parametrize("encoding", ["q", "b"])
@pytest.mark.parametrize(
    "header",
    [
        'Content-Type: image/png; name="{}"',
        'Content-Disposition: attachment; filename="{}"',
        'Content-Disposition: attachment; filename*0="{}"; filename*1=".txt"',
        'Content-Type: image/png\r\nContent-ID: {}',
        "Message-ID: <{}>",
        'From: "{}" <a@example.com>',
    ],
)
@pytest.mark.parametrize("padding", ["", _LONG])
def test_word_without_an_end_is_kept_and_not_decoded_when_long(decoded_lengths, label, encoding, header, padding):
    # The email package decodes a word with no "?=" after it if the text starts with "=".
    def parsed(name: str) -> tuple[object, ...]:
        word = f"=?{name}?{encoding}?=61b-c{padding}"
        raw = f"Subject: s\r\n{header.format(word)}\r\n\r\nbody\r\n".encode()
        message = parse_eml_bytes(raw, source=Path("mail.eml"))
        takeout = _first_header_values(raw, strip_hidden_text=True)
        shown = (message.attachments, message.sender, message.headers, message.attachment_parts, takeout)
        return tuple(repr(value).replace(name, "LABEL") for value in shown)

    shown = parsed(label)
    if padding:
        assert "61b-cyyy" in str(shown)
        assert decoded_lengths == []
    else:
        assert shown == parsed("x-nocode")


def test_name_the_email_package_cannot_read_stays_unread():
    # A "?" or "=" that is not percent-encoded. mail-parser and the email package's
    # default policy find no name in it, so the inline text is also the body.
    parsed = [
        parse_eml_bytes(
            f"Subject: s\r\nContent-Type: text/html\r\nContent-Disposition: inline; filename*=utf-8''=?{label}?q?a?=.html\r\n\r\n<p>Hi</p>".encode(),
            source=Path("mail.eml"),
        )
        for label in ("punycode", "x-nocode")
    ]
    assert [message.html_body for message in parsed] == ["<p>Hi</p>"] * 2
    assert [message.attachments for message in parsed] == [["=_punycode_q_a_=.html"], ["=_x-nocode_q_a_=.html"]]
    assert "''=?punycode?q?a?=.html" in str(parsed[0].attachment_parts[0].disposition)


def test_only_header_fields_are_bounded():
    word = b"=?punycode?q?ab-c?="
    # Folded, because the email package folds long lines when it writes a message.
    long = b"\r\n ".join([word] + [b"y" * 70] * 30)
    text = b"Subject: " + long + b"\r\nContent-Type: text/plain; charset=punycode; x=" + b"y" * 20 + b";\r\n x=1" * 60
    inner = text + b"\r\n\r\n" + text
    raw = (
        b"From: a@example.com\r\nX-Note: " + long + b"\r\nMIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=b\r\n\r\n--b\r\n"
        b"Content-Type: text/plain\r\n\r\n" + text + b"\r\n--b\r\n"
        b"Content-Type: message/rfc822\r\n\r\n" + inner + b"\r\n--b\r\n"
        b"Content-Type: application/octet-stream; name=a.bin\r\n\r\n" + text + b"\r\n--b--\r\n"
    )
    parsed = parse_eml_bytes(raw, source=Path("mail.eml"))
    assert parsed.text_body is not None
    assert parsed.text_body.split() == text.decode().split()
    assert [part.payload for part in parsed.attachment_parts] == [inner, text]
    assert parsed.embedded_messages[0].subject == "ab-c" + " " + " ".join(["y" * 70] * 30)
    # Written out again, the working copy is the message that was sent.
    message = BytesParser(policy=MAIL_POLICY).parsebytes(raw)
    assert bounded_header_count(message) == 3
    assert message.as_bytes(policy=message.policy.clone(linesep="\r\n")) == raw


def test_long_encoded_names_still_decode(tmp_path):
    name = "é" * 300
    word = "=?utf-8?q?" + "=C3=A9" * 300 + "?="
    raw = f'Subject: {word}\r\nContent-Type: application/pdf; name="{word}"\r\n\r\nx'.encode()
    parsed = parse_eml_bytes(raw, source=Path("mail.eml"))
    assert parsed.subject == name
    assert _DEFECT not in str(parsed.defects)


@pytest.mark.parametrize("count", [60, 80, 150, 250])
@pytest.mark.parametrize("sections", [False, True])
def test_long_names_in_rfc_2231_form(count, sections):
    text = quote("書" * count)
    value = f"attachment; filename*=utf-8''{text}.pdf"
    if sections:
        chunks = [text[start:start + 54] for start in range(0, len(text), 54)] + [".pdf"]
        value = "attachment" + "".join(
            f";\r\n filename*{number}*={'' if number else "utf-8''"}{chunk}" for number, chunk in enumerate(chunks)
        )
    raw = f"Subject: s\r\nContent-Type: application/pdf\r\nContent-Disposition: {value}\r\n\r\nx".encode()
    parsed = parse_eml_bytes(raw, source=Path("mail.eml"))
    # A file name has at most 240 bytes, with room for a collision suffix.
    assert parsed.attachments == ["書" * min(count, 78) + ".pdf"]
    assert (_DEFECT in str(parsed.defects)) == (len(value) > 2_000) == (count == 250)


def test_codec_registry_and_email_policy_are_left_alone():
    parse_eml_bytes(_surfaces("punycode")["name_extended"], source=Path("mail.eml"))
    assert codecs.lookup("punycode").name == "punycode"
    assert "=?punycode?" in str(BytesParser(policy=policy.compat32).parsebytes(b"Subject: =?punycode?q?a?=\r\n\r\n")["Subject"])


@pytest.mark.parametrize("header", ["Content-Type", "Content-Disposition"])
@pytest.mark.parametrize("before", [
    'charset="utf-8"',
    "charset=utf-8",
    'charset="idna"',
    "charset=punycode",
    'charset=" idna "',
    'charset="a \\"b\\" c"',
    'charset="a \\"b"',
    'charset="utf-8";\r\n x-note="a\\"; charset=idna"',
    'x-note="open \\\\"; charset="utf-8"',
    'charset="utf-8" (a "quoted" note)',
    'charset=(a "quoted" note) idna (note)',
    "charset*=%70unycode",
    'charset="utf-8"; charset=idna; charset="undefined"',
    'charset="utf-8";\r\n\tx-note=1',
])
@pytest.mark.parametrize("after", [
    'boundary="b; charset=idna"',
    "boundary=\"b;\r\n charset='idna'\"",
    'boundary="b \\"; charset=idna"',
    'name="a; charset*=idna\'\'b"; boundary=charset=idna',
    'boundary=b; x-last="open; charset=idna; charset=punycode',
    'boundary=b; x-last="open \\"; charset=idna',
    "boundary=b; X-Last*",
])
def test_only_the_parameter_that_does_not_fit_is_dropped(header, before, after):
    def parameters(value: str) -> list:
        message = Message()
        message[header] = value
        return message.get_params(header=header, unquote=False)

    bounded = bounded_header(header, f'multipart/mixed; x-long="{_LONG}"; {before}; {after}')
    assert parameters(str(bounded)) == parameters(f"multipart/mixed; {before}; {after}")


@pytest.mark.parametrize("text", [
    "x-not-a-word-42", "x-x-not-a-word-not-a-word-42", "=?x-not-a-word-punycode?q?ab?=",
])
def test_text_the_sender_wrote_is_kept(tmp_path, text):
    raw = (
        f"Subject: s\r\nMessage-ID: <{text}@example.com>\r\nX-Note: a {text} b\r\n"
        "Content-Type: multipart/related; boundary=b\r\n\r\n"
        f'--b\r\nContent-Type: text/html\r\n\r\n<p>hi</p><img src="cid:{text}@x">\r\n'
        f"--b\r\nContent-Type: image/png\r\nContent-ID: <{text}@x>\r\n"
        "Content-Disposition: inline; filename=p.png\r\nContent-Transfer-Encoding: base64\r\n\r\niVBORw0KGgo=\r\n"
        "--b\r\nContent-Type: application/pdf\r\n"
        "Content-Disposition: attachment; filename=x-not-a-word-42.pdf\r\n\r\nx\r\n--b--\r\n"
    ).encode()
    message = parse_eml_bytes(raw, source=Path("mail.eml"))
    assert [part.content_id for part in message.attachment_parts] == [f"{text}@x", None]
    front, _, files, _ = _converted(tmp_path, raw, "a")
    assert front["headers"]["Message-ID"] == f"<{text}@example.com>"
    assert front["headers"]["X-Note"] == f"a {text} b"
    assert sorted(files) == ["p.png", "x-not-a-word-42.pdf"]


@pytest.mark.parametrize("label", ["punycode", "IDNA", "undefined", "punycode*en"])
def test_a_character_can_be_split_between_words_with_unusable_labels(tmp_path, label):
    for number, (first, second) in enumerate([(label, "utf-8"), ("utf-8", label), (label, "idna"), ("undefined", label)]):
        subject = f"=?{first}?q?caf=C3?= =?{second}?b?{base64.b64encode(b'\xa9').decode()}?="
        front, *_ = _converted(tmp_path, f"Subject: {subject}\r\n\r\nx".encode(), str(number))
        assert front["subject"] == "café"


@pytest.mark.parametrize("value", [
    "attachment; (c) filename*0=(x)punycode''ab-c; filename*1*=%61",
    "attachment; filename=punycode''ab-c; filename*1*=%61",
    "attachment; na-me*2*=%61; na-me*01=punycode''ab-c",
    'attachment; filename="=?punycode?q?ab-c?="; x*1*=a; x*0*=b',
    "attachment; filename*0*=punycode''ab-c" + "".join(f"; filename*{number}*={'d' * 100}" for number in range(1, 45)),
])
def test_the_decoder_never_gets_a_long_text(decoded_lengths, value):
    for text in (value, value.replace("ab-c", "ab-c" + _LONG)):
        raw = f"Subject: s\r\nContent-Type: application/pdf\r\nContent-Disposition: {text}\r\n\r\nx".encode()
        parse_eml_bytes(raw, source=Path("mail.eml"))
        str(BytesParser(policy=MAIL_POLICY).parsebytes(raw)["Content-Disposition"])
    assert max(decoded_lengths, default=0) <= 2_000


def test_malformed_and_unknown_words_beside_an_unusable_label_stay_as_sent():
    assert parse_subject("=?punycode?b?a?= =?punycode?q?caf=C3?= =?utf-8?q?=A9?=") == "=?punycode?b?a?= café"
    assert parse_subject("=?punycode?q?=41") == "=?punycode?q?=41"

def _mail(*parts: str, epilogue: tuple[str, ...] = ()) -> bytes:
    """A multipart with BODYTEXT first; ``epilogue`` holds parts after its closing boundary."""
    raw = "From: a@example.com\r\nSubject: s\r\nMIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=b\r\n\r\n"
    raw += "".join(f"--b\r\n{part}\r\n" for part in ("Content-Type: text/plain\r\n\r\nBODYTEXT", *parts)) + "--b--\r\n"
    if epilogue:
        raw += "".join(f"--b\r\n{part}\r\n" for part in epilogue) + "--b--\r\n"
    return raw.encode()


_FILLERS = {
    "spaces": " " * 2_001,
    "folded": ("\r\n " + " " * 900) * 3,
    "comment": f" ({_LONG})",
    "nested_comment": " (a (b \\) \"c\")" + "(" * 1_000 + ")" * 1_000 + ")",
}
_HTML = "<p>visible</p><span style='display:none'>HIDDENTEXT</span>"
_INNER = "From: q@example.com\r\nSubject: inner\r\n\r\nINNER"
_ICS = "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nSUMMARY:Meet\r\nDTSTART:20240101T100000Z\r\nEND:VEVENT\r\nEND:VCALENDAR"


@pytest.mark.parametrize("filler", list(_FILLERS))
def test_type_with_much_space_or_a_long_comment_is_kept(tmp_path, filler):
    space = _FILLERS[filler]
    assert bounded_header("Content-Type", f"text/html{space}; charset=utf-8") == "text/html; charset=utf-8"
    raw = _with_attachment("b", f"multipart/mixed{space}; boundary=b")
    _, body, files, diagnostics = _converted(tmp_path, raw, "multipart")
    assert (body.strip(), files) == ("BODYTEXT", {"x.pdf": b"PDF"})
    assert f"1 {_DEFECT}" in str(diagnostics)
    raw = f"Subject: s\r\nContent-Type: text/html{space}; charset=utf-8\r\n\r\n{_HTML}".encode()
    assert _converted(tmp_path, raw, "html")[1].strip() == "visible"


@pytest.mark.parametrize("filler", list(_FILLERS))
@pytest.mark.parametrize(("header", "content", "name", "shown"), [
    ("Content-Type: text/plain\r\nContent-Disposition: attachment{}", "FILETEXT", "attachment-3.txt", ""),
    ("Content-Type: text/html\r\nContent-Disposition: attachment{}", "FILETEXT", "attachment-3.html", ""),
    ("Content-Type: text/plain\r\nContent-Disposition: attachment{}; filename=n.txt", "FILETEXT", "n.txt", ""),
    ("Content-Type: message/rfc822{}", _INNER, "inner.eml", "INNER"),
    ("Content-Type: text/calendar{}", _ICS, "attachment-3.ics", ""),
    ("Content-Type: application/pdf{}", "PDF", "attachment-3.pdf", ""),
    ("Content-Type: image/png{}\r\nContent-ID: <q>", "PNG", "inline-3.png", ""),
])
def test_part_with_a_long_type_or_disposition_stays_what_it_is(tmp_path, header, content, name, shown, filler):
    front, body, files, diagnostics = _converted(
        tmp_path, _mail(header.format(_FILLERS[filler]) + "\r\n\r\n" + content), "in"
    )
    assert files == {name: content.encode()}
    assert "BODYTEXT" in body and "FILETEXT" not in body and shown in body
    assert ("calendar" in front) == ("calendar" in header)
    assert f"1 {_DEFECT}" in str(diagnostics)


@pytest.mark.parametrize(("value", "expected"), [
    ("a/b" + " " * 1_990 + "; name=n", "a/b; name=n"),
    ("(" * 3_000 + "a/b; name=n", "; name=n"),
    ("a/b (" + "c" * 3_000 + "; name=n", "a/b; name=n"),
    ('a/b "(' + "c" * 3_000 + '"; name=n', 'a/b "(' + "c" * 1_994),
    ("a/" + "b" * 3_000 + "; name=n", "a/" + "b" * 1_998),
    ('a/b "' + ";" * 60 + '"; name=n', 'a/b "' + ";" * 50),
])
def test_text_before_the_first_parameter_is_always_kept(value, expected):
    assert bounded_header("Content-Type", value) == expected


@pytest.mark.parametrize(("part", "text", "files"), [
    (f"Content-Type: text/html{' ' * 2_001}\r\n\r\n<p>EPI</p>", "EPI", {}),
    (f"Content-Type: text/html ({_LONG})\r\n\r\n<p>EPI</p>", "EPI", {}),
    (f"Content-Type: text/html; name={_LONG}.html\r\n\r\n<p>EPI</p>", "", {"y" * 235 + ".html": b"<p>EPI</p>"}),
    ("Content-Type: multipart/mixed" + ";" * 51 + " boundary=c\r\n\r\n--c\r\nContent-Type: text/html\r\n\r\n<p>EPI</p>\r\n--c--", "EPI", {}),
    # Attached files and messages of such a multipart are kept as well.
    ("Content-Type: multipart/mixed" + ";" * 51 + " boundary=c\r\n\r\n--c\r\nContent-Type: application/pdf; name=x.pdf\r\n\r\nPDF\r\n"
     f"--c\r\nContent-Type: message/rfc822\r\n\r\n{_INNER}\r\n--c--", "INNER", {"x.pdf": b"PDF", "inner.eml": _INNER.encode()}),
    # The inner boundary is not restored, so mail-parser's own text is shown.
    ("Content-Type: multipart/mixed; boundary=c\r\n\r\n--c\r\nContent-Type: multipart/mixed" + ";" * 51 + " boundary=d\r\n\r\n"
     "--d\r\nContent-Type: text/html\r\n\r\n<p>EPI</p>\r\n--d--\r\n--c--", "EPI", {}),
    (f"Content-Type: message/rfc822{' ' * 2_001}\r\n\r\n{_INNER}", "INNER", {"inner.eml": _INNER.encode()}),
])
def test_long_field_after_the_closing_boundary_loses_nothing(tmp_path, part, text, files):
    later = "Content-Type: message/rfc822\r\n\r\nSubject: later\r\n\r\nLATER"
    for number, more in enumerate([(), (later,)]):
        _, body, saved, diagnostics = _converted(tmp_path, _mail(epilogue=(part, *more)), str(number))
        assert body.split()[0] == "BODYTEXT" and body.count("BODYTEXT") == 1
        assert text in body and ("LATER" in body) == bool(more)
        # A line break belongs to the boundary line after it.
        assert {name: data.strip() for name, data in saved.items() if name != "later.eml"} == files
        assert ("later.eml" in saved) == bool(more)
        assert f"1 {_DEFECT}" in str(diagnostics)


@pytest.mark.parametrize("subtype", ["plain", "html", "csv"])
@pytest.mark.parametrize("header", [
    "\r\nContent-Disposition: inline; filename{}", "; name{}", "; name{}\r\nContent-Disposition: inline",
])
@pytest.mark.parametrize("value", ["*=utf-8''" + "%E6%BC%A2" * 230 + ".txt", '="' + "漢" * 700 + '.txt"'])
def test_text_part_with_a_long_name_is_only_an_attachment(tmp_path, subtype, header, value):
    part = f"Content-Type: text/{subtype}{header.format(value)}\r\n\r\nFILETEXT"
    name = "漢" * 78 + ".txt"
    _, body, files, diagnostics = _converted(tmp_path, _mail(part), "in")
    assert (body.strip(), files) == ("BODYTEXT", {name: b"FILETEXT"})
    assert f"1 {_DEFECT}" in str(diagnostics)
    assert "including stdlib attachments" not in str(diagnostics)
    # The same when it is the whole message.
    _, body, files, _ = _converted(tmp_path, f"Subject: s\r\n{part}".encode(), "alone")
    assert (body.strip(), files) == ("", {name: b"FILETEXT"})


@pytest.mark.parametrize("parameters", [
    f'boundary="{_LONG}"; boundary=e',
    f'x="{"y" * 1_900}"; boundary="{"r" * 90}"; boundary=e',
    f'boundary*0="{_LONG}"; boundary*1=e',
    f'boundary*0="{_LONG}"; BOUNDARY*1*=e',
    f'Boundary="{_LONG}"; boundary*=utf-8\'\'e',
    f'(note) boundary="{_LONG}"; boundary=e',
    # The section that fits is only the start of the boundary.
    f'boundary*0=e; boundary*1="{_LONG}"',
    f'boundary*0*=utf-8\'\'e; boundary*1="{_LONG}"; boundary*2=e',
    f'boundary*0=e{"; a" * 49}; boundary*1=q',
])
def test_second_boundary_is_not_used_when_the_first_does_not_fit(tmp_path, parameters):
    raw = _with_attachment("e", f"multipart/mixed; {parameters}")
    _, body, files, diagnostics = _converted(tmp_path, raw, "in")
    assert body.strip().startswith("--e") and files == {}
    assert f"1 {_DEFECT}" in str(diagnostics)


def test_later_sections_of_a_dropped_parameter_are_dropped():
    value = f'text/plain; Charset*0="{_LONG}"; charset*1=utf-16; charset=idna; charsets=a; format=flowed'
    assert bounded_header("Content-Type", value) == "text/plain; charsets=a; format=flowed"
    # A whole value is kept when a later parameter with its name does not fit.
    value = f'text/plain; name*0=a; name*1*="{_LONG}"; charset=utf-8; charset*1="{_LONG}"; x*=a; x="{_LONG}"'
    assert bounded_header("Content-Type", value) == "text/plain; charset=utf-8; x*=a"


@pytest.mark.parametrize("field", ["Content-Type: application/pdf; name", "Content-Disposition: attachment; filename"])
@pytest.mark.parametrize("words", [10, 1_000])
def test_a_name_is_decoded_once(monkeypatch, field, words):
    decoded: list[str] = []
    monkeypatch.setattr(mime, "parse_subject", lambda value: decoded.append(str(value)) or parse_subject(value))
    raw = f"Subject: s\r\nX-Other: 1\r\n{field}={'=?utf-8?q?a?=' * words}\r\n\r\nx".encode()
    for _ in range(2):
        decoded.clear()
        parsed = parse_eml_bytes(raw, source=Path("mail.eml"))
        assert len(parsed.attachments) == 1 and parsed.attachments[0].startswith("a" * 10)
        assert sum("=?utf-8?q?a?=" in value for value in decoded) == 1


@pytest.mark.parametrize("words", [1, 200])
def test_split_characters_in_the_subject_of_an_attached_message(words):
    subject = "=?utf-8?q?caf=C3?= =?UTF-8?b?qQ==?= " * words
    raw = f"Content-Type: message/rfc822\r\n\r\nSubject: {subject}\r\n\r\nx".encode()
    parsed = parse_eml_bytes(raw, source=Path("mail.eml"))
    assert parsed.embedded_messages[0].subject == "café" * words
    if words > 1:
        assert parsed.attachments == ["cafe" * 25 + ".eml"]


def test_long_field_with_raw_octets_is_text_that_can_be_written(tmp_path):
    raw = _mail("Content-Type: image/png\r\nContent-ID: <é" + _LONG + ">\r\n\r\nPNG").replace("é".encode(), b"\xe9")
    message = BytesParser(policy=MAIL_POLICY).parsebytes(raw)
    assert str(message.get_payload()[1]["Content-ID"]) == f"<\ufffd{_LONG}>"
    assert list(_converted(tmp_path, raw, "in")[2].values()) == [b"PNG"]


def test_the_limit_counts_octets(tmp_path):
    value = f'multipart/mixed; x="{"漢" * 700}"; boundary=b'
    assert len(value) < 800
    _, body, files, diagnostics = _converted(tmp_path, _with_attachment("b", value), "in")
    assert (body.strip(), files) == ("BODYTEXT", {"x.pdf": b"PDF"})
    assert f"1 {_DEFECT}" in str(diagnostics)


@pytest.mark.parametrize("name", ["content-type", "CONTENT-TYPE", "content-disposition", "Content-disposition"])
def test_field_names_are_matched_in_any_case(tmp_path, name):
    assert bounded_header(name, f"a/b; x={_LONG}; name=n") == "a/b; name=n"
    raw = _with_attachment("b", f"multipart/mixed; x={_LONG}; boundary=b", f"attachment; x={_LONG}; filename=x.pdf")
    raw = re.sub(name.encode(), name.encode(), raw, flags=re.IGNORECASE)
    _, body, files, diagnostics = _converted(tmp_path, raw, "in")
    assert (body.strip(), files) == ("BODYTEXT", {"x.pdf": b"PDF"})
    assert f"2 {_DEFECT}" in str(diagnostics)


def test_long_type_and_disposition_in_an_mbox_record(tmp_path):
    raw = _with_attachment("b", f"multipart/mixed{' ' * 2_001}; boundary=b", f"attachment{' ' * 2_001}; filename=x.pdf")
    archive = tmp_path / "mail.mbox"
    archive.write_bytes(b"From a@example.com Mon Jan  1 10:00:00 2024\r\n" + raw + b"\r\n")
    results = list(convert_mbox(archive, output=tmp_path / "out", bundles=True))
    assert [result.success for result in results] == [True]
    assert results[0].output.read_text(encoding="utf-8").split("---\n", 2)[2].strip() == "BODYTEXT"
    assert [path.read_bytes() for path in (tmp_path / "out").rglob("attachments/*")] == [b"PDF"]


@pytest.mark.parametrize("kind", ["text/plain", "text/html", "text/csv", "text/markdown"])
@pytest.mark.parametrize("fallback", [False, True])
def test_long_named_text_attachment_survives_beside_unnamed_attachments(monkeypatch, kind, fallback):
    if fallback:
        monkeypatch.setattr(mailparser.MailParser, "mime_tree", "")
    named = f"Content-Type: {kind}; name={'x' * 2_001}\r\n\r\nFILE"
    inline_img = "Content-Type: image/png\r\nContent-ID: <q>\r\n\r\nPNG"
    parsed = parse_eml_bytes(_mail(named, inline_img), source=Path("mail.eml"))
    assert parsed.text_body == "BODYTEXT"
    assert parsed.html_body is None
    assert len(parsed.attachments) == 2
    assert any(name.startswith("xxxx") for name in parsed.attachments)
    assert any(name.endswith(".png") for name in parsed.attachments)


@pytest.mark.parametrize("part", [
    f"Content-Type: text/html\r\nContent-Disposition: inline; filename={'x' * 2_001}\r\n\r\n<b>FILE</b>",
    f"Content-Type: text/plain; name={'x' * 2_001}\r\n\r\nFILE",
])
def test_epilogue_long_named_text_attachment_is_not_shown_as_body(part):
    parsed = parse_eml_bytes(_mail(epilogue=(part,)), source=Path("mail.eml"))
    assert parsed.selected_body_kind == "plain"
    assert parsed.text_body == "BODYTEXT"
    assert parsed.html_body is None
    assert len(parsed.attachments) == 1
    assert parsed.attachments[0].startswith("xxxx")


def test_nested_epilogue_multipart_preserves_embedded_message_and_warning_count():
    inner = (
        f"Content-Type: multipart/mixed; boundary=c\r\n\r\n--c\r\n"
        f"Content-Type: multipart/mixed{';' * 51} boundary=d\r\n\r\n--d\r\n"
        f"Content-Type: message/rfc822{' ' * 2_001}\r\n\r\nSubject: inner\r\n\r\nINNER\r\n--d--\r\n--c--"
    )
    parsed = parse_eml_bytes(_mail(epilogue=(inner,)), source=Path("mail.eml"))
    assert parsed.attachments == ["inner.eml"]
    assert [m.text_body for m in parsed.embedded_messages] == ["INNER"]
    assert [d.message for d in parsed.defects if _DEFECT in d.message] == [f"2 {_DEFECT}"]


@pytest.mark.parametrize("boundary", ["d", "d" * 2_001])
def test_nested_epilogue_alternative_keeps_only_selected_branch(boundary):
    inner = (
        f"Content-Type: multipart/mixed; boundary=c\r\n\r\n--c\r\n"
        f"Content-Type: multipart/alternative{';' * 51} boundary={boundary}\r\n\r\n--{boundary}\r\n"
        f"Content-Type: text/plain\r\n\r\nPLAIN\r\n--{boundary}\r\n"
        f"Content-Type: text/html\r\n\r\n<b>HTML</b>\r\n--{boundary}--\r\n--c--"
    )
    parsed = parse_eml_bytes(_mail(epilogue=(inner,)), source=Path("mail.eml"))
    assert parsed.html_body is not None
    assert "BODYTEXT" in parsed.html_body and "<b>HTML</b>" in parsed.html_body
    assert "PLAIN" not in parsed.html_body


def test_balanced_overlong_comment_with_semicolon_does_not_promote_fake_parameter(tmp_path):
    header = f"multipart/mixed ({'x' * 2_001}; boundary=z); boundary=b"
    assert bounded_header("Content-Type", header) == "multipart/mixed; boundary=b"
    _, body, files, diagnostics = _converted(tmp_path, _with_attachment("b", header), "in")
    assert (body.strip(), files) == ("BODYTEXT", {"x.pdf": b"PDF"})
    assert f"1 {_DEFECT}" in str(diagnostics)
    # Short prefix before a semicolon inside an overlong balanced comment stays whole too.
    short_prefix = f"multipart/mixed (a; boundary=z{'x' * 2_001}); boundary=b"
    assert bounded_header("Content-Type", short_prefix) == "multipart/mixed; boundary=b"


def test_dropped_section_refunds_budget_and_cleans_up_after_dropped_whole_parameter():
    # Dropping x*1 refunds x*0's budget so boundary=b still fits.
    refunded = f"multipart/mixed; x*0={'x' * 1_970}; x*1={'x' * 100}; boundary=b"
    assert bounded_header("Content-Type", refunded) == "multipart/mixed; boundary=b"
    # Dropping boundary*1 on the already-dropped-name path still removes earlier boundary*0.
    cleaned = f"multipart/mixed; boundary*0=b; boundary={'x' * 2_001}; boundary*1=d"
    assert bounded_header("Content-Type", cleaned) == "multipart/mixed"


def test_epilogue_nested_restoration_preserves_siblings_raw_bytes_and_alternatives():
    def mp(boundary: str, *parts: str, semis: int = 1, kind: str = "mixed") -> str:
        return (
            f"Content-Type: multipart/{kind}{';' * semis} boundary={boundary}\r\n\r\n"
            + "".join(f"--{boundary}\r\n{part}\r\n" for part in parts)
            + f"--{boundary}--"
        )

    def msg(subject: str, body: str | None = None) -> str:
        return f"Content-Type: message/rfc822\r\n\r\nSubject: {subject}\r\n\r\n{body or subject}"

    # G2-01: sibling forwarded message alongside a nested restored-boundary multipart.
    both = parse_eml_bytes(_mail(epilogue=(mp("c", msg("outer"), mp("d", msg("inner"), semis=51)),)), source=Path("m.eml"))
    assert both.attachments == ["outer.eml", "inner.eml"]
    assert [m.text_body for m in both.embedded_messages] == ["outer", "inner"]

    # G2-02: raw UTF-8 and raw Latin-1 octets survive nested boundary restoration intact.
    utf8_raw = _mail(epilogue=(mp("c", mp("d", msg("inner", "inner\r\ncafé"), semis=51)),))
    utf8_parsed = parse_eml_bytes(utf8_raw, source=Path("m.eml"))
    assert utf8_parsed.attachments == ["inner.eml"]
    assert utf8_parsed.embedded_messages[0].text_body == "inner\r\ncafé"
    assert utf8_parsed.attachment_parts[0].payload is not None and "café".encode() in utf8_parsed.attachment_parts[0].payload

    latin1_raw = _mail(epilogue=(mp("c", mp("d", msg("inner", "LATIN"), semis=51)),)).replace(b"LATIN", b"caf\xe9")
    latin1_parsed = parse_eml_bytes(latin1_raw, source=Path("m.eml"))
    assert latin1_parsed.attachments == ["inner.eml"]
    assert latin1_parsed.attachment_parts[0].payload is not None and b"caf\xe9" in latin1_parsed.attachment_parts[0].payload

    # G2-03: inline named HTML inside an epilogue multipart with an unrestorable boundary stays attachment-only.
    long_b = "d" * 2_001
    inline_html = "Content-Type: text/html\r\nContent-Disposition: inline; filename=f.html\r\n\r\n<b>FILE</b>"
    g2_03 = parse_eml_bytes(_mail(epilogue=(mp("c", mp(long_b, inline_html)),)), source=Path("m.eml"))
    assert g2_03.selected_body_kind == "plain"
    assert g2_03.text_body == "BODYTEXT"
    assert g2_03.html_body is None
    assert g2_03.attachments == ["f.html"]

    # G2-04: readable alternative plus unrestorable alternative preserves selected branches of both.
    plain_hdr = "Content-Type: text/plain\r\n\r\n"
    html_hdr = "Content-Type: text/html\r\n\r\n"
    g2_04 = parse_eml_bytes(
        _mail(epilogue=(mp(
            "c",
            mp("e", plain_hdr + "FIRST", plain_hdr + "SECOND", kind="alternative"),
            mp(long_b, plain_hdr + "THIRD", html_hdr + "<b>FOURTH</b>", kind="alternative"),
            msg("outer"),
        ),)),
        source=Path("m.eml"),
    )
    assert g2_04.html_body is not None
    assert "BODYTEXT" in g2_04.html_body and "SECOND" in g2_04.html_body and "<b>FOURTH</b>" in g2_04.html_body
    assert "FIRST" not in g2_04.html_body and "THIRD" not in g2_04.html_body
    assert g2_04.attachments == ["outer.eml"]


def test_mail_policy_header_fetch_parse_cache_parity_and_bypasses(monkeypatch):
    from dead_letter.core import charset_labels

    charset_labels._cached_mail_policy_fetch.cache_clear()
    baseline = policy.default

    # Cache preserves header name casing, defects, params, and string value.
    for name, value in (
        ("Content-Type", "text/plain; charset=utf-8"),
        ("content-type", "text/plain; charset=utf-8"),
        ("Content-Disposition", 'attachment; filename="report.pdf"'),
        ("Content-Transfer-Encoding", "quoted-printable"),
        ("Content-Type", "text/plain; badparam"),
    ):
        expected = baseline.header_fetch_parse(name, value)
        first = MAIL_POLICY.header_fetch_parse(name, value)
        second = MAIL_POLICY.header_fetch_parse(name, value)
        assert first == expected
        assert second is first
        assert first.name == expected.name == name
        assert [(type(d), str(d)) for d in first.defects] == [(type(d), str(d)) for d in expected.defects]
        assert getattr(first, "params", None) == getattr(expected, "params", None)

    # _BoundedValue must never hit or populate the plain-str cache.
    before = charset_labels._cached_mail_policy_fetch.cache_info()
    bounded = charset_labels._BoundedValue("text/plain; charset=utf-8", "text/plain; charset=utf-8; x=y")
    parsed_bounded = MAIL_POLICY.header_fetch_parse("Content-Type", bounded)
    after = charset_labels._cached_mail_policy_fetch.cache_info()
    assert after == before
    assert parsed_bounded == baseline.header_fetch_parse("Content-Type", str(bounded))

    # LookupError/ValueError fallback returns _unfolded(value) identically through cache.
    def fail_fetch(_self, _name, _value):
        raise LookupError("unknown codec")

    monkeypatch.setattr(policy.EmailPolicy, "header_fetch_parse", fail_fetch)
    charset_labels._cached_mail_policy_fetch.cache_clear()
    bad_value = "text/plain;\r\n charset=no-such-charset"
    assert MAIL_POLICY.header_fetch_parse("Content-Type", bad_value) == charset_labels._unfolded(bad_value)
    assert MAIL_POLICY.header_fetch_parse("Content-Type", bad_value) == charset_labels._unfolded(bad_value)
    assert charset_labels._cached_mail_policy_fetch.cache_info().hits == 1


