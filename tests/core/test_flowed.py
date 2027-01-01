"""RFC 3676 ``format=flowed`` decoding, alone and through a conversion."""

from __future__ import annotations

from email import policy
from email.parser import BytesParser
from pathlib import Path

import pytest

from dead_letter.core import mime
from dead_letter.core._flowed import decode_flowed, is_flowed
from dead_letter.core._pipeline import convert
from dead_letter.core.mime import parse_eml_bytes
from dead_letter.core.types import ConvertOptions, ThreadMode


@pytest.mark.parametrize("sent, delsp, expected", [
    ("", False, ""),
    ("one \ntwo \nthree\nfour", False, "one two three\nfour"),
    ("one \ntwo \nthree\nfour", True, "onetwothree\nfour"),
    ("one  \ntwo", True, "one two"),
    ("fixed\nlines\n\n  stay\n", False, "fixed\nlines\n\n stay\n"),
    # A blank line ends a paragraph and is kept, also a stuffed one.
    ("one \n\ntwo", False, "one \n\ntwo"),
    ("one \n \ntwo", True, "one \n\ntwo"),
    ("one \n", False, "one \n"),
    # Quote depth: only lines of one depth join.
    ("> a \n> b\n> c", False, "> a b\n> c"),
    (">a \n>b", False, ">a b"),
    ("> a \n>> b \n>> c\n> d", False, "> a \n>> b c\n> d"),
    ("> a \nanswer", False, "> a \nanswer"),
    ("answer \n> a", True, "answer \n> a"),
    ("> > a \n> > b\n> c", False, "> > a b\n> c"),
    ("> > a \n>> b", False, "> > a b"),
    ("> a \n> > b", False, "> a \n> > b"),
    ("> a \n>\n> b", False, "> a \n>\n> b"),
    # One stuffed space goes before a line is read.
    (" >From here \n >From there", False, ">From here >From there"),
    (" From \n  indented", False, "From  indented"),
    # The signature separator is fixed, its space is kept and nothing joins it.
    ("Bye \n-- \nAlice", False, "Bye \n-- \nAlice"),
    ("Bye \n-- \nAlice", True, "Bye \n-- \nAlice"),
    ("Bye\n -- \nAlice", False, "Bye\n-- \nAlice"),
    ("> Bye\n> -- \n> Alice", False, "> Bye\n> -- \n> Alice"),
    ("-- x \ny", False, "-- x y"),
    ("--  \ny", False, "--  y"),
    # Line ends stay those of the message; no other character ends a line.
    ("one \r\ntwo\r\n\r\nthree\r\n", False, "one two\r\n\r\nthree\r\n"),
    ("one \r\ntwo \r\n", True, "onetwo \r\n"),
    ("one \u2028two \nthree\x0cfour", False, "one \u2028two three\x0cfour"),
    ("one\u00a0\ntwo\t\nthree", False, "one\u00a0\ntwo\t\nthree"),
])
def test_decode_flowed(sent: str, delsp: bool, expected: str) -> None:
    assert decode_flowed(sent, delsp=delsp) == expected


def test_decode_flowed_keeps_every_other_character() -> None:
    import random

    rng = random.Random(3676)
    for _ in range(3000):
        text = "".join(rng.choice([" ", ">", "a", "-- ", "\n", "\r\n", "b "]) for _ in range(rng.randrange(30)))
        decoded = decode_flowed(text)
        # Quote marks of a joined line go; nothing else but white space does.
        assert [c for c in decoded if c in "ab-"] == [c for c in text if c in "ab-"]
        # A text without flowed or stuffed lines does not change.
        fixed = "\n".join(line.strip(" \r") for line in text.split("\n"))
        assert decode_flowed(fixed) == fixed


def _part(content_type: str):
    return BytesParser(policy=policy.default).parsebytes(f"Content-Type: {content_type}\n\nx".encode())


@pytest.mark.parametrize("content_type, expected", [
    ("text/plain; format=flowed", True),
    ('TEXT/PLAIN; Format="Flowed"; DelSp=Yes', True),
    ("text/plain; charset=utf-8; format*0=flo; format*1=wed", True),
    ("text/plain; format*=utf-8''flowed", True),
    ("text/plain", False),
    ("text/plain; format=fixed", False),
    ("text/plain; x-format=flowed", False),
    ("text/html; format=flowed", False),
    ("text/markdown; format=flowed", False),
])
def test_is_flowed_reads_the_declaration_only(content_type: str, expected: bool) -> None:
    assert is_flowed(_part(content_type)) is expected


def _eml(content_type: str, body: bytes, extra: str = "") -> bytes:
    return (
        "From: Bob <bob@example.test>\r\nTo: Alice <alice@example.test>\r\nSubject: Plan\r\n"
        f"MIME-Version: 1.0\r\nContent-Type: {content_type}\r\n{extra}\r\n"
    ).encode() + body


@pytest.mark.parametrize("charset", ["", "; charset=us-ascii", "; charset=utf-8", "; charset=iso-8859-1"])
def test_body_part_is_unwrapped_only_when_declared(charset: str) -> None:
    body = b"one \r\ntwo\r\n"

    flowed = parse_eml_bytes(_eml(f"text/plain{charset}; format=flowed", body), source="a.eml")
    fixed = parse_eml_bytes(_eml(f"text/plain{charset}", body), source="a.eml")

    assert flowed.text_body.split() == ["one", "two"]
    assert "one two" in flowed.text_body
    assert "one \n" in fixed.text_body.replace("\r\n", "\n")
    assert not flowed.defects


@pytest.mark.parametrize("encoding, body", [
    ("quoted-printable", b"caf=C3=A9 =\r\nau lait =20\r\nsucr=C3=A9\r\n"),
    ("base64", b"Y2Fmw6kgYXUgbGFpdCAKc3VjcsOpCg=="),
])
def test_transfer_encoding_is_read_before_the_format(encoding: str, body: bytes) -> None:
    raw = _eml("text/plain; charset=utf-8; format=flowed", body, f"Content-Transfer-Encoding: {encoding}\r\n")
    assert "café au lait" in parse_eml_bytes(raw, source="a.eml").text_body
    assert "\n" not in parse_eml_bytes(raw, source="a.eml").text_body.strip()


def test_each_part_keeps_its_own_format() -> None:
    raw = _eml("multipart/mixed; boundary=b", (
        b"--b\r\nContent-Type: text/plain; format=flowed; delsp=yes\r\n\r\nflow \r\ning\r\n"
        b"--b\r\nContent-Type: text/plain\r\n\r\nfixed \r\nlines\r\n"
        b"--b\r\nContent-Type: text/html; format=flowed\r\n\r\n<pre>html \r\nlines</pre>\r\n--b--\r\n"
    ))
    parsed = parse_eml_bytes(raw, source="a.eml")
    text = parsed.text_body.replace("\r\n", "\n")
    assert "flowing" in text
    assert "fixed \nlines" in text
    assert parsed.html_body is not None
    assert "<pre>html \nlines</pre>" in parsed.html_body.replace("\r\n", "\n")
    assert [s.text.strip() for s in parsed.sequential_body_segments if s.kind == "plain"][0] == "flowing"


def test_attached_text_file_is_not_changed() -> None:
    raw = _eml("multipart/mixed; boundary=b", (
        b"--b\r\nContent-Type: text/plain\r\n\r\nbody\r\n"
        b"--b\r\nContent-Type: text/plain; format=flowed; name=a.txt\r\n"
        b"Content-Disposition: attachment; filename=a.txt\r\n\r\none \r\ntwo\r\n--b--\r\n"
    ))
    parsed = parse_eml_bytes(raw, source="a.eml")
    assert parsed.text_body.strip() == "body"
    assert parsed.attachment_parts[0].payload.replace(b"\r\n", b"\n").startswith(b"one \ntwo")
    assert not parsed.defects


def test_attached_message_body_is_unwrapped() -> None:
    inner = _eml("text/plain; format=flowed", b"one \r\ntwo\r\n")
    raw = _eml("multipart/mixed; boundary=b", (
        b"--b\r\nContent-Type: text/plain\r\n\r\nouter\r\n"
        b"--b\r\nContent-Type: message/rfc822\r\n\r\n" + inner + b"\r\n--b--\r\n"
    ))
    assert "one two" in parse_eml_bytes(raw, source="a.eml").embedded_messages[0].text_body


def test_text_without_a_known_part_keeps_its_lines_and_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the part there is no declaration, so the text stays as sent."""
    raw = _eml("text/plain; format=flowed", b"one \r\ntwo\r\n")
    read_body = mime._read_body

    def without_plain_parts(*args: object):
        reading = read_body(*args)  # type: ignore[arg-type]
        reading.plain_parts.clear()
        return reading

    monkeypatch.setattr(mime, "_read_body", without_plain_parts)
    parsed = parse_eml_bytes(raw, source="a.eml")

    assert parsed.text_body.replace("\r\n", "\n").strip() == "one \ntwo"
    assert [defect.code for defect in parsed.defects] == ["format_flowed_unmapped"]


def _convert(raw: bytes, tmp_path: Path, **options: object) -> str:
    source = tmp_path / "message.eml"
    source.write_bytes(raw)
    output = tmp_path / "message.md"
    result = convert(source, output=output, options=ConvertOptions(**options))  # type: ignore[arg-type]
    assert result.success, result.error
    rendered = output.read_text(encoding="utf-8")[4:].partition("---\n")[2].strip()
    output.unlink()
    return rendered


REPLY = (
    "The long answer goes \r\non here.\r\n\r\n"
    "Il giorno gio 5 mar 2026 alle ore 10:23 \r\nAlice <alice@example.test> \r\nha scritto:\r\n\r\n"
    "> The earlier question \r\n> is long too.\r\n>> Deeper text \r\n>> wraps.\r\n\r\n"
    "-- \r\nBob\r\n"
).encode()


def test_reply_splits_after_its_attribution_is_unwrapped(tmp_path: Path) -> None:
    # Three physical lines: the reply reader alone joins at most two.
    raw = _eml("text/plain; charset=utf-8; format=flowed", REPLY)

    assert _convert(raw, tmp_path) == "The long answer goes on here."
    structured = _convert(raw, tmp_path, thread_mode=ThreadMode.STRUCTURED)
    assert structured.startswith(
        "The long answer goes on here.\n\n"
        "## From Alice <alice@example.test> (gio 5 mar 2026 alle ore 10:23)\n\n"
        "The earlier question is long too."
    )
    assert "Deeper text wraps." in structured
    assert "Bob" not in structured


def test_signature_separator_survives_decoding(tmp_path: Path) -> None:
    raw = _eml("text/plain; format=flowed; delsp=yes", b"Hel \r\nlo.\r\n-- \r\nBob\r\n")

    assert _convert(raw, tmp_path) == "Hello."
    assert _convert(raw, tmp_path, strip_signatures=False).endswith("Bob")


# --- Lone CR ------------------------------------------------------------------


@pytest.mark.parametrize("sent, delsp, expected", [
    ("one \rtwo\r", False, "one two\r"),
    ("one \rtwo\r", True, "onetwo\r"),
    ("one \rtwo \r\nthree \nfour\rfive", False, "one two three four\rfive"),
    ("> a \r> b\r\r-- \rBob", True, "> ab\r\r-- \rBob"),
    ("one \u2028two \u2029\rthree\x85", False, "one \u2028two \u2029\rthree\x85"),
])
def test_a_lone_cr_ends_a_line(sent: str, delsp: bool, expected: str) -> None:
    assert decode_flowed(sent, delsp=delsp) == expected


# --- Only the declaring body part ------------------------------------------------


def _mixed(*parts: tuple[str, bytes]) -> bytes:
    body = b"".join(b"--b\r\n" + headers.encode() + b"\r\n\r\n" + text + b"\r\n" for headers, text in parts)
    return _eml("multipart/mixed; boundary=b", body + b"--b--\r\n")


def test_flowed_part_does_not_change_how_a_fixed_sibling_is_decoded() -> None:
    fixed = ("Content-Type: text/plain; charset=us-ascii", "fixed \r\ncafé".encode())
    plain = ("Content-Type: text/plain; charset=us-ascii", b"one \r\ntwo")
    flowed = ("Content-Type: text/plain; charset=us-ascii; format=flowed", b"one \r\ntwo")

    before = parse_eml_bytes(_mixed(plain, fixed), source="a.eml")
    after = parse_eml_bytes(_mixed(flowed, fixed), source="a.eml")

    assert before.text_body_parts == ("one \r\ntwo", "fixed \r\ncafé")
    assert after.text_body_parts == ("one two", "fixed \r\ncafé")
    assert [d.code for d in after.defects] == [d.code for d in before.defects]


def test_equal_fixed_and_flowed_parts_are_told_apart() -> None:
    fixed = ("Content-Type: text/plain", b"one \r\ntwo")
    flowed = ("Content-Type: text/plain; format=flowed", b"one \r\ntwo")
    for parts, expected in (
        ((fixed, flowed), ("one \r\ntwo", "one two")), ((flowed, fixed), ("one two", "one \r\ntwo")),
    ):
        assert parse_eml_bytes(_mixed(*parts), source="a.eml").text_body_parts == expected


@pytest.mark.parametrize("disposition", [
    "Content-Disposition: attachment; filename=a.txt", "Content-Disposition: attachment",
    "Content-Disposition: inline; filename=a.txt",
])
def test_flowed_attachment_gives_no_warning(disposition: str) -> None:
    raw = _mixed(
        ("Content-Type: text/plain; charset=us-ascii", "body \r\ncafé".encode()),
        (f"Content-Type: text/plain; format=flowed\r\n{disposition}", b"one \r\ntwo"),
    )
    parsed = parse_eml_bytes(raw, source="a.eml")
    assert "body \n" in parsed.text_body.replace("\r\n", "\n")
    assert "format_flowed_unmapped" not in [defect.code for defect in parsed.defects]


# --- A literal ">" at a line start ------------------------------------------------

LITERAL = "> 500 units are needed."
# The renderer escapes an authored ">", so Markdown shows it and reads no quote.
SHOWN = "&gt; 500 units are needed."


def _flowed(text: str, *, delsp: bool) -> bytes:
    return _eml(
        "text/plain; charset=utf-8; format=flowed" + ("; delsp=yes" if delsp else ""),
        text.replace("\n", "\r\n").encode(),
    )


@pytest.mark.parametrize("strip_hidden", [False, True])
@pytest.mark.parametrize("delsp", [False, True])
@pytest.mark.parametrize("sent, latest", [
    (f"Answer\nOn 5 Mar 2026 Bob wrote:\n> question\n\n {LITERAL}\n",
     f"Answer\n\nOn 5 Mar 2026 Bob wrote:\n\n> question\n\n{SHOWN}"),
    (f"Answer\nOn 5 Mar 2026 Bob wrote:\n> one\n {LITERAL}\n> two\n",
     f"Answer\n\nOn 5 Mar 2026 Bob wrote:\n\n> one\n\n{SHOWN}"),
    (f"Answer\n {LITERAL}\n\nOn 5 Mar 2026 Bob wrote:\n> question\n", f"Answer\n{SHOWN}"),
    # It is no quote below an undated line, so that line is no attribution.
    (f"On reflection Bob wrote:\n {LITERAL}\nEnd\n", f"On reflection Bob wrote:\n{SHOWN}\nEnd"),
    (f" {LITERAL}\n", SHOWN),
    (" >From here\n ordinary\n", "&gt;From here\nordinary"),
])
def test_stuffed_literal_quote_mark_is_authored_text(
    sent: str, latest: str, delsp: bool, strip_hidden: bool, tmp_path: Path,
) -> None:
    assert _convert(_flowed(sent, delsp=delsp), tmp_path, strip_hidden_text=strip_hidden) == latest


@pytest.mark.parametrize("delsp", [False, True])
def test_stuffed_literal_quote_mark_in_structured_mode(delsp: bool, tmp_path: Path) -> None:
    sent = f"Top\n\nVon: Jan\nGesendet: 5. März 2026 10:30\nAn: Bob\nBetreff: Plan\n\n> deep\n {LITERAL}\n"
    rendered = _convert(_flowed(sent, delsp=delsp), tmp_path, thread_mode=ThreadMode.STRUCTURED)
    assert rendered.endswith(f"deep\n{SHOWN}")


def test_literal_quote_mark_leaves_no_trace(tmp_path: Path) -> None:
    """The internal token is never shown, and the sender's own look-alikes are kept."""
    own = "\ue000dead-letter-literal-\ue001> kept \ue000 \ue001 \uf8ff"
    text = f"{own}\n\u200b {LITERAL}\n{LITERAL}\x1b[31m\n\nOn 5 Mar 2026 Bob wrote:\n> question\n"
    sent = text.replace(f"\n{LITERAL}", f"\n {LITERAL}")
    for mode in ThreadMode:
        rendered = _convert(_flowed(sent, delsp=False), tmp_path, thread_mode=mode)
        assert rendered.startswith(own.replace(">", "&gt;") + "\n")
        assert rendered.count("dead-letter-literal") == 1
        assert rendered.count(SHOWN) == 2

    parsed = parse_eml_bytes(_flowed(f"a\n {LITERAL}\n", delsp=False), source="a.eml")
    assert parsed.text_body.replace("\r\n", "\n").rstrip() == f"a\n{LITERAL}"


def test_literal_quote_mark_in_one_of_several_parts(tmp_path: Path) -> None:
    raw = _mixed(
        ("Content-Type: text/plain", b"> fixed"),
        ("Content-Type: text/plain; format=flowed",
         f"Answer\r\nOn 5 Mar 2026 Bob wrote:\r\n> question\r\n\r\n {LITERAL}".encode()),
    )
    assert _convert(raw, tmp_path).endswith(f"> question\n\n{SHOWN}")
