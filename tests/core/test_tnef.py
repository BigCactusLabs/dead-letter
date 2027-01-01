"""Outlook TNEF (``winmail.dat``) parts of MIME messages: the stream, its limits, and every conversion path.

All input is built here from the published [MS-OXTNEF] specification; no file of a
real mailbox or of another project is used.
"""

from __future__ import annotations

import base64
import builtins
import random
import socket
import struct
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import yaml

from dead_letter.core import ConversionOutput, ConvertOptions, convert, convert_bytes, convert_to_bundle
from dead_letter.core import _cfb, _msg
from dead_letter.core._cfb import CompoundBudget, CompoundBudgetError
from dead_letter.core._msg import parse_msg_bytes
from dead_letter.core._pipeline import convert_to_bundle_with_diagnostics
from dead_letter.core._tnef import PropertyStream, TnefFormatError, TnefReader, iter_attributes
from dead_letter.core.mime import parse_eml_bytes
from dead_letter.core.types import ParsedEmail
from tests.core.test_msg import attachment as msg_attachment, build_msg, html_rtf, lzfu, mela

SIGNATURE = b"\x78\x9f\x3e\x22"
PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic image"
ICS = (
    b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//x//EN\r\nBEGIN:VEVENT\r\nUID:1\r\n"
    b"DTSTART:20260302T090000Z\r\nSUMMARY:Planning session\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
)
IID_IMESSAGE = UUID("00020307-0000-0000-C000-000000000046").bytes_le
IID_ISTORAGE = UUID("0000000B-0000-0000-C000-000000000046").bytes_le
OUTER = "Outer plain text."


# Builder -------------------------------------------------------------------------


def attribute(level: int, identifier: int, data: bytes, *, checksum: int | None = None) -> bytes:
    total = sum(data) & 0xFFFF if checksum is None else checksum
    return struct.pack("<BII", level, identifier, len(data)) + data + struct.pack("<H", total)


def tnef(*attributes: bytes) -> bytes:
    return SIGNATURE + b"\x01\x00" + b"".join(attributes)


def padded(data: bytes) -> bytes:
    return data + bytes(-len(data) % 4)


def sized(data: bytes) -> bytes:
    return struct.pack("<I", len(data)) + padded(data)


@dataclass(frozen=True)
class Raw:
    """A property value with its type, already in wire form."""

    kind: int
    data: bytes


@dataclass(frozen=True)
class Named:
    """A property with a name: a number or a string."""

    name: int | str
    value: Any


def wire(value: Any) -> Raw:
    if isinstance(value, Raw):
        return value
    if isinstance(value, bool):
        return Raw(0x000B, struct.pack("<I", value))
    if isinstance(value, int):
        return Raw(0x0003, struct.pack("<i", value))
    if isinstance(value, str):
        return Raw(0x001F, struct.pack("<I", 1) + sized(value.encode("utf-16-le") + b"\0\0"))
    return Raw(0x0102, struct.pack("<I", 1) + sized(value))


def ansi(data: bytes) -> Raw:
    return Raw(0x001E, struct.pack("<I", 1) + sized(data + b"\0"))


def obj(iid: bytes, data: bytes) -> Raw:
    return Raw(0x000D, struct.pack("<I", 1) + sized(iid + data))


def properties(values: dict[int, Any]) -> bytes:
    out = [struct.pack("<I", len(values))]
    for identifier, value in values.items():
        name = b""
        if isinstance(value, Named):
            name = bytes(range(16))
            if isinstance(value.name, int):
                name += struct.pack("<II", 0, value.name)
            else:
                name += struct.pack("<I", 1) + sized(value.name.encode("utf-16-le") + b"\0\0")
            value = value.value
        raw = wire(value)
        out.append(struct.pack("<HH", raw.kind, identifier) + name + raw.data)
    return b"".join(out)


codepage = lambda page: attribute(1, 0x00069007, struct.pack("<II", page, 0))  # noqa: E731
props = lambda values: attribute(1, 0x00069003, properties(values))  # noqa: E731
legacy_body = lambda data: attribute(1, 0x0002800C, data + b"\0")  # noqa: E731
message_class = lambda name: attribute(1, 0x00078008, name + b"\0")  # noqa: E731


def file(name: str | None, data: bytes | None, values: dict[int, Any] | None = None, *, kind: int = 1) -> bytes:
    """One attachment: legacy title and data, and a property stream when it has properties."""
    out = attribute(2, 0x00069002, struct.pack("<HIHHI", kind, 0xFFFFFFFF, 32, 32, 0))
    if name is not None:
        out += attribute(2, 0x00018010, name.encode("cp1252") + b"\0")
    if data is not None:
        out += attribute(2, 0x0006800F, data)
    if values is not None:
        out += attribute(2, 0x00069005, properties(values))
    return out


def embedded(data: bytes) -> bytes:
    return file("Untitled", None, {0x3705: 5, 0x3701: obj(IID_IMESSAGE, data)})


def child(subject: str, *attributes: bytes, body: str | None = None) -> bytes:
    values: dict[int, Any] = {0x0037: subject, 0x0C1A: f"Sender of {subject}"}
    if body is not None:
        values[0x1000] = body
    return tnef(props(values), *attributes)


def part(
    data: bytes, kind: str = "application/ms-tnef", name: str | None = "winmail.dat", *, disposition: str = "attachment",
) -> bytes:
    suffix = f'; name="{name}"' if name else ""
    header = f"Content-Type: {kind}{suffix}\r\nContent-Transfer-Encoding: base64\r\n"
    if disposition:
        header += f"Content-Disposition: {disposition}" + (f'; filename="{name}"' if name else "") + "\r\n"
    return header.encode() + b"\r\n" + base64.encodebytes(data).replace(b"\n", b"\r\n")


def text(content: str, kind: str = "text/plain") -> bytes:
    return f"Content-Type: {kind}; charset=utf-8\r\n\r\n{content}\r\n".encode()


def eml(*parts: bytes, body: str | None = OUTER, subject: str = "Outer") -> bytes:
    """A multipart message; ``body`` None leaves the plain-text part out."""
    head = (
        f"From: Sender <sender@example.test>\r\nTo: reader@example.test\r\nSubject: {subject}\r\n"
        "Date: Mon, 02 Mar 2026 09:00:00 +0000\r\nMIME-Version: 1.0\r\n"
        f'Content-Type: multipart/mixed; boundary="=={subject}=="\r\n\r\n'
    ).encode()
    entries = [*([] if body is None else [text(body)]), *parts]
    delimiter = f"--=={subject}==".encode()
    return head + b"".join(delimiter + b"\r\n" + entry + b"\r\n" for entry in entries) + delimiter + b"--\r\n"


def forward(raw: bytes) -> bytes:
    return b"Content-Type: message/rfc822\r\nContent-Disposition: attachment\r\n\r\n" + raw


# Readers -------------------------------------------------------------------------


def front(markdown: str | None) -> dict[str, Any]:
    assert markdown is not None
    return yaml.safe_load(markdown.split("---\n")[1])


def shown(markdown: str | None) -> str:
    assert markdown is not None
    return markdown.split("---\n", 2)[2]


def run(raw: bytes, **options: Any) -> ConversionOutput:
    output = convert_bytes(raw, options=ConvertOptions(**options), include_attachment_payloads=True)
    assert output.success, output.error
    return output


def codes(output: ConversionOutput) -> list[str]:
    return [warning["code"] for warning in output.warnings]


def payloads(output: ConversionOutput) -> dict[str, bytes]:
    return {entry.filename: entry.payload for entry in output.attachment_parts}


def parse(raw: bytes, **options: Any) -> ParsedEmail:
    return parse_eml_bytes(raw, source="input.eml", **options)


def limit(monkeypatch: pytest.MonkeyPatch, **limits: int) -> None:
    monkeypatch.setattr(_cfb, "CompoundBudget", partial(CompoundBudget, **limits))


def read(data: bytes, **limits: int) -> Any:
    return TnefReader(CompoundBudget(**limits)).read(memoryview(data))


# Detection and preservation --------------------------------------------------------


SIMPLE = tnef(
    attribute(1, 0x00089006, struct.pack("<I", 0x10000)), codepage(1252), message_class(b"IPM.Note"),
    props({0x1000: "Inner text."}), file("report.txt", b"report bytes"),
)


@pytest.mark.parametrize(("kind", "name"), [
    ("application/ms-tnef", "winmail.dat"),
    ("application/vnd.ms-tnef", "WINMAIL.DAT"),
    ("application/octet-stream", "winmail.dat"),
    ("application/octet-stream", "Win.Dat"),
    ("application/octet-stream", "mail.tnef"),
    ("application/ms-tnef", "anything.bin"),
])
def test_container_is_read_and_kept(kind: str, name: str) -> None:
    output = run(eml(part(SIMPLE, kind, name)))
    assert output.attachments == [name, "report.txt"]
    assert payloads(output) == {name: SIMPLE, "report.txt": b"report bytes"}
    assert front(output.markdown)["tnef"] == {
        "present": True, "attachment": name, "extracted_attachments": ["report.txt"], "body_fallback": "none",
    }
    assert codes(output) == [] and OUTER in shown(output.markdown) and "Inner text" not in shown(output.markdown)


def test_container_without_a_name_or_as_the_whole_message() -> None:
    output = run(eml(part(SIMPLE, name=None, disposition="")))
    assert output.attachments == ["attachment-3.bin", "report.txt"]
    assert front(output.markdown)["tnef"]["attachment"] == "attachment-3.bin"
    whole = b"From: a@example.test\r\nSubject: Whole\r\nMIME-Version: 1.0\r\n" + part(SIMPLE)
    output = run(whole)
    assert output.attachments == ["winmail.dat", "report.txt"] and "Inner text." in shown(output.markdown)


@pytest.mark.parametrize("name", ["winmail.dat", "other.tnef"])
def test_other_file_with_the_name_is_left_alone(name: str) -> None:
    data = b"not a container"
    output = run(eml(part(data, "application/octet-stream", name)))
    assert payloads(output) == {name: data} and codes(output) == []
    assert "tnef" not in front(output.markdown)


def test_container_under_another_name_and_type_is_an_ordinary_file() -> None:
    output = run(eml(part(SIMPLE, "application/octet-stream", "data.bin")))
    assert payloads(output) == {"data.bin": SIMPLE} and "tnef" not in front(output.markdown)


@pytest.mark.parametrize("data", [b"not a container", b"", SIGNATURE, SIMPLE[:-3]])
def test_declared_container_that_is_not_readable(data: bytes) -> None:
    output = run(eml(part(data)))
    assert payloads(output) == {"winmail.dat": data} and codes(output) == ["tnef_unreadable"]
    assert front(output.markdown)["tnef"] == {"present": True, "attachment": "winmail.dat", "readable": False}
    assert output.diagnostics is not None
    assert (output.diagnostics["state"], output.diagnostics["confidence"]) == ("degraded", "medium")
    assert shown(output.markdown).strip() == OUTER


def test_unreadable_container_is_never_shown_as_text() -> None:
    raw = eml(b"Content-Type: application/ms-tnef\r\n\r\nreadable but no container\r\n", body=None)
    output = run(raw)
    assert "readable but" not in shown(output.markdown) and codes(output) == ["tnef_unreadable"]


def test_undecodable_container_names_no_attachment() -> None:
    raw = eml(
        b'Content-Type: application/ms-tnef; name="winmail.dat"\r\nContent-Transfer-Encoding: base64\r\n\r\nA\r\n',
        body=None,
    )
    output = run(raw)
    assert front(output.markdown)["tnef"] == {"present": True, "attachment": None, "readable": False}
    assert "tnef_unreadable" in codes(output)
    assert shown(output.markdown).strip() == "*[Unreadable Outlook TNEF content omitted]*"


@pytest.mark.parametrize("include_payloads", [True, False])
def test_large_container_is_not_stubbed(include_payloads: bool) -> None:
    large = random.Random(1).randbytes(400_000)
    data = tnef(props({0x1000: "Inner text."}), file("large.bin", large))
    for kind, name in (("application/ms-tnef", "x.bin"), ("application/octet-stream", "winmail.dat")):
        raw = eml(part(data, kind, name), body=None)
        parsed = parse(raw, include_attachment_payloads=include_payloads, include_inline_data_uris=False)
        assert parsed.attachments == [name, "large.bin"]
        assert [entry.payload for entry in parsed.attachment_parts] == ([data, large] if include_payloads else [])


def test_bundle_and_flat_conversion(tmp_path: Path) -> None:
    source = tmp_path / "mail.eml"
    data = tnef(file("note.txt", b"one"), file("../../note.txt", b"two"), file("C:\\x\\NUL", b"three"))
    source.write_bytes(eml(part(b"zero", "text/csv", "note.txt"), part(data)))
    flat = convert(source, output=tmp_path / "flat.md")
    assert flat.success and flat.attachments == ["note.txt", "winmail.dat", "note.txt", "note.txt", "_NUL"]
    info = front((tmp_path / "flat.md").read_text())["tnef"]
    assert info["extracted_attachments"] == ["note.txt", "note.txt", "_NUL"]

    bundle = convert_to_bundle(source, bundle_root=tmp_path / "out", source_handling="copy")
    assert bundle.success and bundle.bundle is not None
    written = {path.name: path.read_bytes() for path in (bundle.bundle / "attachments").iterdir()}
    assert written == {
        "note.txt": b"zero", "winmail.dat": data, "note-2.txt": b"one", "note-3.txt": b"two", "_NUL": b"three",
    }
    assert front((bundle.bundle / "message.md").read_text())["tnef"] == {
        "present": True, "attachment": "winmail.dat",
        "extracted_attachments": ["note-2.txt", "note-3.txt", "_NUL"], "body_fallback": "none",
    }


def test_several_containers_are_summed_up() -> None:
    first, second = tnef(file("a.txt", b"a")), tnef(props({0x1000: "Second text."}), file("b.txt", b"b"))
    output = run(eml(part(first), part(b"damaged", name="bad.dat"), part(second, name="win.dat"), body=None))
    assert output.attachments == ["winmail.dat", "a.txt", "bad.dat", "win.dat", "b.txt"]
    assert front(output.markdown)["tnef"] == {
        "present": True, "attachment": "winmail.dat", "containers": ["winmail.dat", "bad.dat", "win.dat"],
        "readable": False, "extracted_attachments": ["a.txt", "b.txt"], "body_fallback": "plain",
    }
    assert shown(output.markdown).strip() == (
        "Second text.\n\n*[Unreadable Outlook TNEF content omitted; original bytes preserved in attachment `bad.dat`]*"
    )
    assert output.diagnostics is not None and output.diagnostics["state"] == "review_recommended"


# Body ----------------------------------------------------------------------------


HTML = b"<html><body><p>From <b>HTML</b></p></body></html>"
RTF_HTML = lzfu(html_rtf(rb"{\*\htmltag64 <p>}From RTF{\v  secret words} HTML{\*\htmltag72 </p>}"))
RTF_TEXT = mela(rb"{\rtf1\ansi From RTF{\v  secret words} text}")
ALL_BODIES = {0x1013: HTML, 0x1009: RTF_HTML, 0x1000: "From PR_BODY"}


@pytest.mark.parametrize(("values", "legacy", "source", "expected"), [
    (ALL_BODIES, b"From attBody", "html", "From **HTML**"),
    ({**ALL_BODIES, 0x1013: b""}, b"From attBody", "rtf_html", "From RTF HTML"),
    ({**ALL_BODIES, 0x1013: b"<html><body><br></body></html>"}, b"From attBody", "rtf_html", "From RTF HTML"),
    ({0x1009: RTF_TEXT, 0x1000: "From PR_BODY"}, b"From attBody", "plain", "From PR_BODY"),
    ({0x1009: RTF_TEXT, 0x1000: " \r\n"}, b"From attBody", "plain", "From attBody"),
    ({0x1009: RTF_TEXT}, None, "rtf_plain", "From RTF text"),
    ({0x1013: Raw(0x001E, ansi(HTML).data)}, None, "html", "From **HTML**"),
])
@pytest.mark.parametrize("outer", [None, " \r\n", "\u200b"])
def test_body_fallback_order(
    outer: str | None, values: dict[int, Any], legacy: bytes | None, source: str, expected: str,
) -> None:
    data = tnef(codepage(1252), *([] if legacy is None else [legacy_body(legacy)]), props(values))
    output = run(eml(part(data), body=outer))
    assert shown(output.markdown).strip() == expected and codes(output) == []
    assert front(output.markdown)["tnef"] == {"present": True, "attachment": "winmail.dat", "body_fallback": source}
    assert output.diagnostics is not None
    assert output.diagnostics["selected_body"] == ("html" if "html" in source else "plain")


@pytest.mark.parametrize("outer", [
    text("Visible outer"),
    text("<p>Visible outer</p>", "text/html"),
    text('<img src="https://example.test/photo.jpg" alt="Visible outer" width="400" height="300">', "text/html"),
])
def test_visible_outer_body_always_wins(outer: bytes) -> None:
    data = tnef(legacy_body(b"INNER"), props({0x1013: b"<p>INNER</p>", 0x1000: "INNER"}), file("a.txt", b"a"))
    output = run(eml(outer, part(data), body=None))
    assert "Visible outer" in shown(output.markdown) and "INNER" not in shown(output.markdown)
    assert front(output.markdown)["tnef"]["body_fallback"] == "none" and "a.txt" in output.attachments
    assert output.markdown is not None
    without = run(eml(outer, body=None))
    assert shown(output.markdown) == shown(without.markdown)


def test_damaged_rtf_is_not_reported_when_no_body_is_needed() -> None:
    data = tnef(props({0x1009: b"broken rtf"}))
    assert codes(run(eml(part(data)))) == []
    output = run(eml(part(data), body=None))
    assert codes(output) == ["msg_rtf_unreadable"] and "content omitted" in shown(output.markdown)


def test_outer_body_counts_as_the_options_show_it() -> None:
    hidden = text('<div style="display:none">HIDDEN OUTER</div>', "text/html")
    raw = eml(hidden, part(SIMPLE), body=None)
    output = run(raw)
    assert shown(output.markdown).strip() == "Inner text."
    assert output.diagnostics is not None and output.diagnostics["stripped_hidden_text"]["count"] == 1
    output = run(raw, strip_hidden_text=False)
    assert shown(output.markdown).strip() == "HIDDEN OUTER"
    assert front(output.markdown)["tnef"]["body_fallback"] == "none"


def test_html_fallback_is_cleaned_like_any_html() -> None:
    html = (
        b"<p>Shown<script>alert(1)</script></p><div style='display:none'>INJECTED</div>"
        b"<p onclick='x()'>te\xe2\x80\x8bxt</p>"
    )
    output = run(eml(part(tnef(props({0x1013: html, 0x3FDE: 65001}))), body=None))
    assert shown(output.markdown).split() == ["Shown", "text"]
    assert output.diagnostics is not None
    assert "css_display_none" in output.diagnostics["stripped_hidden_text"]["reasons"]


@pytest.mark.parametrize(("page", "data", "expected"), [
    (1251, "Привет".encode("cp1251"), "Привет"), (932, "日本語".encode("cp932"), "日本語"), (99999, b"caf\xe9", "café"),
])
def test_ansi_text_uses_the_code_page_of_the_stream(page: int, data: bytes, expected: str) -> None:
    for stream in (tnef(codepage(page), legacy_body(data)), tnef(codepage(page), props({0x1000: ansi(data)}))):
        assert shown(run(eml(part(stream), body=None)).markdown).strip() == expected
    if page != 99999:
        stream = tnef(props({0x3FFD: page, 0x1000: ansi(data)}))
        assert shown(run(eml(part(stream), body=None)).markdown).strip() == expected


def image(name: str, content_id: str, data: bytes = PNG) -> bytes:
    return file(name, data, {0x3705: 1, 0x3712: content_id, 0x370E: "image/png", 0x3714: 4})


def test_inline_images_of_both_sides_resolve() -> None:
    html = b'<p>See <img src="cid:in@x" alt="in"> <img src="cid:out@x" alt="out"> <img src="cid:both@x" alt="b"></p>'
    outer = [
        b"Content-Type: image/png\r\nContent-Transfer-Encoding: base64\r\nContent-ID: <%s>\r\n"
        b'Content-Disposition: inline; filename="%s.png"\r\n\r\n' % (cid, cid[:3]) + base64.encodebytes(PNG + cid)
        for cid in (b"out@x", b"both@x")
    ]
    data = tnef(props({0x1013: html}), image("in.png", "in@x"), image("both.png", "both@x"))
    raw = eml(*outer, part(data), body=None)
    output = run(raw, embed_inline_images=True)
    body = shown(output.markdown)
    assert f"data:image/png;base64,{base64.b64encode(PNG).decode()}" in body
    assert f"data:image/png;base64,{base64.b64encode(PNG + b'out@x').decode()}" in body
    assert "cid:both@x" in body and "inline_image_embed_skipped" in codes(output)  # Never the wrong image.
    assert payloads(output)["in.png"] == PNG
    parsed = parse(raw)
    assert parsed.inline_cid_to_filename == {"out@x": "out.png", "in@x": "in.png"}
    assert parsed.ambiguous_inline_cids == {"both@x"}


def test_stripped_signature_image_is_not_listed(tmp_path: Path) -> None:
    html = b'<p>Hello</p><div class="gmail_signature"><img src="cid:logo@x"></div>'
    source = tmp_path / "mail.eml"
    source.write_bytes(eml(
        part(tnef(props({0x1013: html}), image("logo.png", "logo@x"), file("a.txt", b"a"))), body=None,
    ))
    assert convert(source, output=tmp_path / "flat.md").attachments == ["winmail.dat", "a.txt"]
    bundle = convert_to_bundle(source, bundle_root=tmp_path / "out", source_handling="copy")
    assert [path.name for path in bundle.attachments] == ["winmail.dat", "a.txt"] and bundle.markdown is not None
    for markdown in (tmp_path / "flat.md", bundle.markdown):
        assert front(markdown.read_text())["tnef"]["extracted_attachments"] == ["a.txt"]


def test_signature_image_never_removes_the_container(tmp_path: Path) -> None:
    html = '<p>Hello</p><div class="gmail_signature"><img src="cid:box@x"></div>'
    container = b"Content-ID: <box@x>\r\n" + part(SIMPLE)
    source = tmp_path / "mail.eml"
    source.write_bytes(eml(text(html, "text/html"), container, body=None))
    bundle = convert_to_bundle(source, bundle_root=tmp_path / "out", source_handling="copy")
    assert [path.name for path in bundle.attachments] == ["winmail.dat", "report.txt"]
    assert convert(source, output=tmp_path / "flat.md").attachments == ["winmail.dat", "report.txt"]


# Attachments -----------------------------------------------------------------------


@pytest.mark.parametrize("attachment", [
    file("invite.ics", ICS), file("x", ICS, {0x370E: "text/calendar; charset=utf-8", 0x3707: "invite.ics"}),
])
def test_calendar_file(attachment: bytes) -> None:
    raw = eml(part(tnef(attachment)))
    output = run(raw)
    matter = front(output.markdown)
    assert "Planning session" in matter["calendar"][0] and len(matter["calendar_events"]) == 1
    assert payloads(output)["invite.ics"] == ICS
    assert "calendar" not in front(run(raw, no_calendar_summary=True).markdown)


def test_names_and_bytes_from_properties() -> None:
    data = tnef(
        file("SHORT~1.TXT", b"legacy data", {0x3707: "A long name.txt", 0x3704: "SHORT~1.TXT"}),
        file(None, None, {0x3704: "only.bin", 0x3701: b"property data"}),
        file("empty.txt", b""),
        file(None, b"unnamed", {0x370E: "application/pdf"}),
        file("pic.txt", b"kept") + attribute(2, 0x00068011, b"metafile icon") + attribute(2, 0x00069999, b"other"),
    )
    output = run(eml(part(data)))
    assert payloads(output) == {
        "winmail.dat": data, "A long name.txt": b"legacy data", "only.bin": b"property data", "empty.txt": b"",
        "attachment-4.pdf": b"unnamed", "pic.txt": b"kept",
    }
    assert codes(output) == []


def run_sealed(raw: bytes, monkeypatch: pytest.MonkeyPatch) -> ConversionOutput:
    """Convert where any look at a file or a network address is an error."""
    touched: list[Any] = []

    def refuse(*args: Any, **_options: Any) -> Any:
        touched.append(args)
        raise AssertionError("outside access")

    with monkeypatch.context() as patch:
        for owner, name in (
            (builtins, "open"), (Path, "open"), (Path, "stat"), (Path, "exists"), (Path, "resolve"),
            (socket, "socket"), (socket, "create_connection"),
        ):
            patch.setattr(owner, name, refuse)
        output = convert_bytes(raw, options=ConvertOptions(), include_attachment_payloads=True)
    assert touched == [] and output.success, output.error
    return output


def metadata_only(method: int) -> bytes:
    target = "https://example.test/secret/plan.docx" if method == 7 else r"\\server.example.test\share\plan.docx"
    return tnef(
        file("a.txt", b"a"),
        file(None, None if method == 6 else b"stray", {
            0x3705: method, 0x3707: target, 0x370D: target, 0x3701: obj(IID_ISTORAGE, b"ole"),
        }),
        file("b.txt", b"b"),
    )


@pytest.mark.parametrize(("method", "code"), [
    *((method, "msg_external_reference_attachment") for method in (2, 3, 4, 7)), (6, "msg_ole_attachment_skipped"),
])
def test_references_and_ole_objects_are_only_listed(method: int, code: str, monkeypatch: pytest.MonkeyPatch) -> None:
    output = run_sealed(eml(part(metadata_only(method))), monkeypatch)
    assert output.attachments == ["winmail.dat", "a.txt", "plan.docx", "b.txt"] and codes(output) == [code]
    assert list(payloads(output)) == ["winmail.dat", "a.txt", "b.txt"]
    assert front(output.markdown)["tnef"]["extracted_attachments"] == ["a.txt", "b.txt"]
    assert output.diagnostics is not None
    assert output.diagnostics["attachments"] == {"referenced": 4, "retained": 3}
    assert output.markdown is not None and "server.example" not in output.markdown


def test_references_in_flat_and_bundle_output(tmp_path: Path) -> None:
    source = tmp_path / "mail.eml"
    source.write_bytes(eml(part(metadata_only(4)), part(b"tail", "text/csv", "tail.csv")))
    names = ["winmail.dat", "a.txt", "plan.docx", "b.txt", "tail.csv"]
    assert convert(source, output=tmp_path / "flat.md").attachments == names
    bundle, diagnostics = convert_to_bundle_with_diagnostics(
        source, bundle_root=tmp_path / "out", source_handling="delete",
    )
    assert bundle.bundle is not None and bundle.markdown is not None and diagnostics is not None
    assert sorted(path.name for path in (bundle.bundle / "attachments").iterdir()) == sorted(
        name for name in names if name != "plan.docx"
    )
    for markdown in (tmp_path / "flat.md", bundle.markdown):
        assert front(markdown.read_text())["attachments"] == names
    # A name that never had bytes is not lost with the source.
    assert [w["code"] for w in diagnostics["warnings"]] == ["msg_external_reference_attachment"]


def test_ole_object_by_its_render_data() -> None:
    output = run(eml(part(tnef(file("Drawing", b"ole", kind=2)))))
    assert output.attachments == ["winmail.dat", "Drawing"] and codes(output) == ["msg_ole_attachment_skipped"]


def test_signed_package_is_an_ordinary_file() -> None:
    data = tnef(message_class(b"IPM.Note.SMIME"), file("smime.p7m", b"package", {0x370E: "application/pkcs7-mime"}))
    output = run(eml(part(data), body=None))
    assert output.attachments == ["winmail.dat", "smime.p7m"] and "security" not in front(output.markdown)


# Attached messages -------------------------------------------------------------------


def test_embedded_message_forms() -> None:
    stream = child("Stream", file("inner.txt", b"inner"), body="Stream text.")
    bare = properties({0x0037: "Bare", 0x0C1A: "Bare sender", 0x1000: "Bare text."})
    compound = build_msg({0x0037: "Compound", 0x1000: "Compound text."})
    data = tnef(
        embedded(stream), embedded(bare), embedded(compound),
        file("no method", None, {0x3701: obj(IID_IMESSAGE, child("Implied", body="Implied text."))}),
        file("last.txt", b"last"),
    )
    output = run(eml(part(data)))
    body = shown(output.markdown)
    places = [body.index(words) for words in (OUTER, "Stream text.", "Bare text.", "Compound text.", "Implied text.")]
    assert places == sorted(places) and body.count("## Attached message") == 4
    assert "## Attached message from Sender of Stream" in body
    assert output.attachments == ["winmail.dat", "last.txt", "inner.txt"] and codes(output) == []
    assert output.attachment_parts[2].from_attached_message


def nested_messages(depth: int) -> bytes:
    data = child(f"Level {depth}", body=f"Text {depth}.")
    for level in range(depth - 1, 0, -1):
        data = child(f"Level {level}", embedded(data), body=f"Text {level}.")
    return data


def test_depth_of_embedded_messages() -> None:
    output = run(eml(part(tnef(embedded(nested_messages(5))))))
    body = shown(output.markdown)
    assert "Text 3." in body and "Text 4." not in body and codes(output) == ["msg_embedded_limit_exceeded"]
    # Attached MIME messages around the container count too.
    raw = eml(forward(eml(forward(eml(part(tnef(embedded(nested_messages(2)))), subject="F2")), subject="F1")))
    output = run(raw)
    body = shown(output.markdown)
    assert "Text 1." in body and "Text 2." not in body and codes(output) == ["msg_embedded_limit_exceeded"]


def test_number_of_embedded_messages() -> None:
    messages = [embedded(child(f"M{index}", body=f"Inner {index}.")) for index in range(20)]
    output = run(eml(part(tnef(*messages))))
    assert shown(output.markdown).count("## Attached message") == 16 and codes(output) == ["msg_embedded_limit_exceeded"]
    forwards = [forward(eml(subject=f"F{index}", body=f"Forward {index}.")) for index in range(10)]
    for parts in ([*forwards, part(tnef(*messages))], [part(tnef(*messages)), *forwards]):
        output = run(eml(*parts))
        body = shown(output.markdown)
        assert body.count("## Attached message") == 16 and "Forward 9." in body
        assert codes(output) == ["msg_embedded_limit_exceeded"]


def test_container_in_a_forward_uses_up_the_count_for_later_forwards() -> None:
    messages = [embedded(child(f"M{index}", body=f"Inner {index}.")) for index in range(14)]
    inner = eml(part(tnef(*messages, file("deep.txt", b"deep"))), subject="First")
    output = run(eml(forward(inner), *(forward(eml(subject=f"F{i}", body=f"Forward {i}.")) for i in range(3))))
    body = shown(output.markdown)
    assert body.count("## Attached message") == 16 and "Forward 0." in body and "Forward 1." not in body
    assert codes(output) == ["msg_embedded_limit_exceeded"]
    assert "deep.txt" in output.attachments


def test_container_in_a_forwarded_message(tmp_path: Path) -> None:
    inner = eml(part(tnef(props({0x1000: "Forwarded inner text."}), file("deep.txt", b"deep"))), body=None, subject="F")
    source = tmp_path / "mail.eml"
    source.write_bytes(eml(forward(inner)))
    output = run(source.read_bytes())
    assert "Forwarded inner text." in shown(output.markdown) and "tnef" not in front(output.markdown)
    assert payloads(output)["deep.txt"] == b"deep" and output.attachments.count("winmail.dat") == 1
    assert all(entry.from_attached_message for entry in output.attachment_parts if entry.filename == "deep.txt")
    assert convert(source, output=tmp_path / "flat.md").attachments == output.attachments

    output = run(eml(forward(eml(part(b"damaged"), body=None, subject="F"))))
    assert codes(output) == ["tnef_unreadable"] and "content omitted" in shown(output.markdown)
    assert output.diagnostics is not None and output.diagnostics["state"] == "review_recommended"


def test_damaged_embedded_message_is_left_out() -> None:
    for bad in (child("X", body="X text.")[:-1], b"\xff" * 40, _cfb.SIGNATURE + bytes(8)):
        output = run(eml(part(tnef(embedded(bad), file("a.txt", b"a")))))
        assert codes(output) == ["tnef_part_unreadable"] and output.attachments == ["winmail.dat", "a.txt"]
        assert "## Attached message" not in shown(output.markdown)


def test_notice_in_a_bundle_names_the_container(tmp_path: Path) -> None:
    source = tmp_path / "mail.eml"
    armor = "-----BEGIN PGP MESSAGE-----\n\nabcd\n-----END PGP MESSAGE-----"
    source.write_bytes(eml(
        part(b"other", "text/csv", "winmail.dat"),
        part(tnef(*(embedded(child(f"M{i}", file("x.p7m", b"x"), body=armor)) for i in range(2)))),
    ))
    bundle = convert_to_bundle(source, bundle_root=tmp_path / "out", source_handling="copy")
    assert bundle.markdown is not None
    assert front(bundle.markdown.read_text())["tnef"]["attachment"] == "winmail-2.dat"


# Nested containers ------------------------------------------------------------------


def test_nested_container() -> None:
    inner = tnef(props({0x1000: "Nested text."}), file("deep.txt", b"deep"), embedded(child("N", body="N text.")))
    data = tnef(file("winmail.dat", inner), file("after.txt", b"after"))
    output = run(eml(part(data), body=None))
    assert [entry.payload for entry in output.attachment_parts] == [data, inner, b"deep", b"after"]
    assert output.attachments == ["winmail.dat", "winmail.dat", "deep.txt", "after.txt"] and codes(output) == []
    assert shown(output.markdown).startswith("\nNested text.") and "N text." in shown(output.markdown)
    # The same inside an attached message.
    output = run(eml(part(tnef(embedded(child("M", file("winmail.dat", inner)))))))
    assert "Nested text." in shown(output.markdown) and "deep.txt" in output.attachments
    # Without the signature it is a file.
    output = run(eml(part(tnef(file("winmail.dat", b"other"), file("x", b"bad", {0x370E: "application/ms-tnef"})))))
    assert output.attachments == ["winmail.dat", "winmail.dat", "x"] and codes(output) == ["tnef_part_unreadable"]


def test_recursion_bomb() -> None:
    data = tnef(file("end.txt", b"end"))
    for _ in range(40):
        data = tnef(file("winmail.dat", data), file("winmail.dat", data[:50]))
    output = run(eml(part(data)))
    assert set(codes(output)) == {"msg_embedded_limit_exceeded", "tnef_part_unreadable"}
    assert output.attachments.count("winmail.dat") == 9 and "end.txt" not in output.attachments
    assert output.attachment_parts[0].payload == data and OUTER in shown(output.markdown)


def test_wide_bomb_is_bounded_by_the_shared_budget() -> None:
    data = tnef(*[file("f", b"x")] * 200)
    for _ in range(3):
        data = tnef(*[file("winmail.dat", data)] * 12)
    output = run(eml(part(data)))
    assert "tnef_budget_exceeded" in codes(output) and len(output.attachments) < 4_096


# Properties ------------------------------------------------------------------------


def test_every_property_type_advances_exactly() -> None:
    fixed = {
        0x0002: 4, 0x0003: 4, 0x0004: 4, 0x0005: 8, 0x0006: 8, 0x0007: 8, 0x000A: 4, 0x000B: 4, 0x0014: 8, 0x0040: 8,
        0x0048: 16,
    }
    values: dict[int, Any] = {}
    for index, (kind, size) in enumerate(fixed.items()):
        values[0x6000 + index] = Raw(kind, b"\x07" * size)
        values[0x6100 + index] = Raw(0x1000 | kind, struct.pack("<I", 3) + b"\x07" * size * 3)
    for index, kind in enumerate((0x001E, 0x001F, 0x0102)):
        values[0x6200 + index] = Raw(0x1000 | kind, struct.pack("<I", 2) + sized(b"odd") + sized(b"longer"))
    values |= {
        0x8001: Named(0x8233, 5), 0x8002: Named("Odd", "named text"), 0x8003: Named("Keywords", b"\x01"),
        0xFFFE: Named("", Raw(0x101F, struct.pack("<I", 1) + sized(b"a\0"))),
        0x6300: obj(IID_ISTORAGE, b""), 0x1000: "After all of them.", 0x0E07: Raw(0x0002, struct.pack("<hH", -2, 0)),
    }
    data = properties(values)
    stream = PropertyStream(memoryview(data), CompoundBudget())
    assert stream.text(0x1000) == "After all of them." and stream.number(0x0E07) == -2
    assert stream.text(0x8002) is None
    output = run(eml(part(tnef(attribute(1, 0x00069003, data))), body=None))
    assert shown(output.markdown).strip() == "After all of them." and codes(output) == []


@pytest.mark.parametrize("data", [
    b"", b"\x01", struct.pack("<I", 0xFFFFFFFF), struct.pack("<I", 2) + bytes(12),
    struct.pack("<IHH", 1, 0x0099, 0x1000) + bytes(8),  # An unknown type.
    struct.pack("<IHH", 1, 0x100D, 0x1000) + bytes(8),  # Several objects.
    struct.pack("<IHHII", 1, 0x001F, 0x1000, 2, 0),  # Two values of a single one.
    struct.pack("<IHHII", 1, 0x001F, 0x1000, 0, 0),
    struct.pack("<IHHII", 1, 0x0102, 0x1000, 1, 0xFFFFFFFF),
    struct.pack("<IHHII", 1, 0x000D, 0x3701, 1, 4) + bytes(4),  # Too short for its interface.
    struct.pack("<IHHI", 1, 0x1003, 0x1000, 0xFFFFFFFF) + bytes(8),
    struct.pack("<IHHI", 1, 0x101F, 0x1000, 0xFFFFFFFF) + bytes(8),
    struct.pack("<IHH", 1, 0x0003, 0x8000) + bytes(16) + struct.pack("<II", 7, 0) + bytes(4),  # Kind of name.
    struct.pack("<IHH", 1, 0x0003, 0x8000) + bytes(16) + struct.pack("<II", 1, 0x7FFFFFFF) + bytes(4),
], ids=[
    "empty", "cut count", "count over the limit", "count over the bytes", "unknown type", "several objects",
    "two values", "no value", "length", "short object", "fixed values", "sized values", "kind of name", "name length",
])
def test_malformed_properties(data: bytes) -> None:
    budget = CompoundBudget()
    with pytest.raises(TnefFormatError) as caught:
        PropertyStream(memoryview(data), budget)
    assert caught.value.code == "tnef_unreadable" and budget.nodes <= 1
    stream = tnef(legacy_body(b"Legacy text"), attribute(1, 0x00069003, data), file("a.txt", b"a"))
    output = run(eml(part(stream), body=None))
    assert codes(output) == ["tnef_part_unreadable"] and shown(output.markdown).strip() == "Legacy text"
    stream = tnef(file("a.txt", b"a") + attribute(2, 0x00069005, data))
    output = run(eml(part(stream)))
    assert codes(output) == ["tnef_part_unreadable"] and payloads(output)["a.txt"] == b"a"


def test_damaged_body_properties_leave_a_notice() -> None:
    output = run(eml(part(tnef(attribute(1, 0x00069003, b"\xff" * 9))), body=None))
    assert codes(output) == ["tnef_part_unreadable"] and "content omitted" in shown(output.markdown)
    assert output.diagnostics is not None and output.diagnostics["confidence"] == "low"


# Damage and limits ---------------------------------------------------------------------


def damaged_streams() -> dict[str, bytes]:
    good = file("a.txt", b"a")
    return {
        "checksum": tnef(good, attribute(1, 0x0002800C, b"INNER", checksum=1)),
        "level": tnef(good, attribute(3, 0x0002800C, b"INNER")),
        "level zero": tnef(good, attribute(0, 0x0002800C, b"INNER")),
        "cut record": tnef(good)[:-1],
        "cut header": tnef(good) + b"\x01\x02",
        "no checksum": tnef(good) + struct.pack("<BII", 1, 1, 0),
        "length": tnef(good) + struct.pack("<BII", 1, 1, 0xFFFFFFFF) + bytes(64),
        "no key": SIGNATURE + b"\x01",
    }


@pytest.mark.parametrize("name", damaged_streams())
@pytest.mark.parametrize("outer", [OUTER, None])
def test_damaged_stream_is_kept_and_reported(name: str, outer: str | None, tmp_path: Path) -> None:
    data = damaged_streams()[name]
    with pytest.raises(TnefFormatError):
        read(data)
    source = tmp_path / "mail.eml"
    source.write_bytes(eml(part(data), body=outer))
    bundle, diagnostics = convert_to_bundle_with_diagnostics(source, bundle_root=tmp_path, source_handling="copy")
    assert bundle.success and [path.read_bytes() for path in bundle.attachments] == [data]
    assert bundle.markdown is not None and diagnostics is not None
    markdown = bundle.markdown.read_text()
    assert front(markdown)["tnef"] == {"present": True, "attachment": "winmail.dat", "readable": False}
    assert [warning["code"] for warning in diagnostics["warnings"]] == ["tnef_unreadable"]
    if outer is None:
        assert (diagnostics["state"], diagnostics["confidence"]) == ("review_recommended", "low")
        assert shown(markdown).strip() == (
            "*[Unreadable Outlook TNEF content omitted; original bytes preserved in attachment `winmail.dat`]*"
        )
    else:
        assert shown(markdown).strip() == OUTER and diagnostics["confidence"] == "medium"


@pytest.mark.parametrize("limits", [
    {"max_total_bytes": len(SIMPLE) - 1}, {"max_total_bytes": 0}, {"max_nodes": 3}, {"max_nodes": 0},
])
def test_stream_over_a_limit(monkeypatch: pytest.MonkeyPatch, limits: dict[str, int]) -> None:
    with pytest.raises(CompoundBudgetError):
        read(SIMPLE, **limits)
    limit(monkeypatch, **limits)
    output = run(eml(part(SIMPLE), body=None))
    assert codes(output) == ["tnef_budget_exceeded"] and payloads(output) == {"winmail.dat": SIMPLE}
    assert front(output.markdown)["tnef"]["readable"] is False and output.diagnostics is not None
    assert output.diagnostics["confidence"] == "low" and "content omitted" in shown(output.markdown)


def test_containers_share_one_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    limit(monkeypatch, max_total_bytes=len(SIMPLE) * 2 - 1)
    for raw in (
        eml(part(SIMPLE), part(SIMPLE, name="win.dat")),
        eml(forward(eml(part(SIMPLE), subject="F")), part(SIMPLE + attribute(1, 1, b""), name="win.dat")),
    ):
        output = run(raw)
        assert codes(output) == ["tnef_budget_exceeded"] and output.attachments.count("report.txt") == 1


def test_bytes_are_charged_once_before_they_are_read() -> None:
    budget = CompoundBudget(max_total_bytes=len(SIMPLE))
    TnefReader(budget).read(memoryview(SIMPLE))
    assert budget.total_bytes == len(SIMPLE)
    budget = CompoundBudget(max_total_bytes=100)
    with pytest.raises(CompoundBudgetError):
        # A wrong checksum would be a format error, but these bytes are never summed.
        list(iter_attributes(memoryview(tnef(attribute(1, 1, bytes(200), checksum=9))), budget))
    assert budget.total_bytes == 6


def test_rtf_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    limit(monkeypatch, max_rtf_bytes=20)
    output = run(eml(part(tnef(props({0x1009: RTF_TEXT, 0x1000: "Plain"}))), body=None))
    assert codes(output) == ["msg_rtf_unreadable"] and shown(output.markdown).strip() == "Plain"


def test_every_truncation_and_random_damage_is_contained() -> None:
    data = tnef(
        codepage(1252), props({**ALL_BODIES, 0x8001: Named("N", "v")}), image("i.png", "i@x"),
        embedded(child("M", file("winmail.dat", SIMPLE), body="M text.")),
    )
    read(data)
    for end in range(len(data)):
        try:
            read(data[:end])
        except TnefFormatError:
            pass
    rng = random.Random(7)
    offsets = [offset for offset in range(6, len(data))]
    for _ in range(300):
        position = rng.choice(offsets)
        changed = bytearray(data)
        delta = rng.randrange(1, 256)
        changed[position] = (changed[position] + delta) & 0xFF
        output = run(eml(part(bytes(changed)), body=None))
        assert output.attachment_parts[0].payload == bytes(changed)


def test_damage_with_matching_checksums_is_contained() -> None:
    stream = properties({**ALL_BODIES, 0x8001: Named("N", "v"), 0x3FDE: 1252})
    rng = random.Random(8)
    for _ in range(400):
        changed = bytearray(stream)
        for _ in range(rng.randrange(1, 4)):
            changed[rng.randrange(len(changed))] = rng.choice((0, 1, 0x10, 0x7F, 0x80, 0xFF))
        data = tnef(attribute(1, 0x00069003, bytes(changed)), file("a.txt", b"a") + attribute(2, 0x00069005, bytes(changed)))
        output = run(eml(part(data), body=None))
        assert output.attachment_parts[0].payload == data


# Surfaces ------------------------------------------------------------------------------


def test_conversion_in_memory_touches_nothing_outside(monkeypatch: pytest.MonkeyPatch) -> None:
    data = tnef(props(ALL_BODIES), image("i.png", "i@x"), file("invite.ics", ICS))
    output = run_sealed(eml(part(data), body=None), monkeypatch)
    assert output.attachments == ["winmail.dat", "i.png", "invite.ics"]


@pytest.mark.parametrize("suffix", [".emlx", ".mbox"])
def test_other_mime_sources(suffix: str, tmp_path: Path) -> None:
    raw = eml(part(SIMPLE), body=None).replace(b"\r\n", b"\n")
    if suffix == ".emlx":
        source = tmp_path / "1.emlx"
        source.write_bytes(b"%d\n" % len(raw) + raw)
        bundle = convert_to_bundle(source, bundle_root=tmp_path / "out", source_handling="copy")
        assert bundle.success and bundle.markdown is not None
        markdown = bundle.markdown
    else:
        from dead_letter.core import convert_mbox

        source = tmp_path / "mail.mbox"
        source.write_bytes(b"From sender@example.test Mon Mar  2 09:00:00 2026\n" + raw + b"\n")
        assert [item.success for item in convert_mbox(source, output=tmp_path / "out", bundles=True)] == [True]
        markdown, = (tmp_path / "out").rglob("*.md")
    assert "Inner text." in markdown.read_text()
    assert (markdown.parent / "attachments" / "winmail.dat").read_bytes() == SIMPLE
    assert (markdown.parent / "attachments" / "report.txt").read_bytes() == b"report bytes"


def test_maildir(tmp_path: Path) -> None:
    from dead_letter.core import convert_maildir

    for name in ("cur", "new", "tmp"):
        (tmp_path / "mail" / name).mkdir(parents=True)
    (tmp_path / "mail" / "cur" / "1.host:2,S").write_bytes(eml(part(SIMPLE), body=None))
    result, = convert_maildir(tmp_path / "mail", output=tmp_path / "out")
    assert result.attachments == ["winmail.dat", "report.txt"] and result.output is not None
    assert "Inner text." in result.output.read_text()


def test_container_in_a_signed_outlook_message_shares_its_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    signed = eml(part(tnef(*(embedded(child(f"M{i}", body=f"Inner {i}.")) for i in range(20)))))
    raw = build_msg(
        {0x001A: "IPM.Note.SMIME.MultipartSigned"}, drop=(0x1000,),
        attachments=[msg_attachment("smime.p7m", signed[signed.index(b"Content-Type"):], "multipart/signed")],
    )
    parsed = parse_msg_bytes(raw, source="mail.msg")
    assert parsed.attachments == ["winmail.dat"] and len(parsed.embedded_messages) == 16
    assert [defect.code for defect in parsed.defects] == ["msg_embedded_limit_exceeded"]
    assert parsed.tnef_info is not None
    monkeypatch.setattr(_msg, "CompoundBudget", partial(CompoundBudget, max_embedded_messages=3))
    assert len(parse_msg_bytes(raw, source="mail.msg").embedded_messages) == 3
