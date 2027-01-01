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
from dead_letter.core._pipeline import convert_to_bundle_with_diagnostics, convert_with_markdown
from dead_letter.core._tnef import PropertyStream, TnefFormatError, TnefReader, iter_attributes
from dead_letter.core.mime import parse_eml_bytes
from dead_letter.core.types import ParsedEmail
from tests.core.test_msg import (
    attachment as msg_attachment,
    build_msg,
    html_rtf,
    lzfu,
    mela,
    message as msg_message,
    nested as msg_nested,
)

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


# Shared limits over attached MIME messages ------------------------------------------------


def encoded_forward(raw: bytes, kind: str = "message/rfc822", name: str = "forward.eml") -> bytes:
    """An attached message in base64, whose parts are in no list of the message around it."""
    return part(raw, kind, name)


def plain_eml(subject: str) -> bytes:
    return eml(subject=subject, body=f"Text of {subject}.")


@pytest.mark.parametrize("at_end", [True, False])
@pytest.mark.parametrize("wrap", [forward, encoded_forward])
def test_forwards_before_the_container_count_in_all(wrap: Any, at_end: bool) -> None:
    """T-1 (a): 2 forwards with 9 more in each are 20 messages."""
    branches = [
        wrap(eml(*(wrap(plain_eml(f"B{b}N{n}")) for n in range(9)), subject=f"B{b}", body=f"Text of B{b}."))
        for b in range(2)
    ]
    container = part(tnef(embedded(child("Inner", body="Inner text.")), file("a.txt", b"a")))
    output = run(eml(*([*branches, container] if at_end else [container, *branches])))
    body = shown(output.markdown)
    assert body.count("## Attached message") == 16 and "Text of B1N4." in body and "Text of B1N5." not in body
    assert "a.txt" in output.attachments
    # The encoding of a message is a defect of its own.
    assert [code for code in codes(output) if code != "mime_defect"] == ["msg_embedded_limit_exceeded"]
    # Without a container nothing changes: only the forwards of each message are limited.
    output = run(eml(*branches))
    assert shown(output.markdown).count("## Attached message") == 20
    assert "msg_embedded_limit_exceeded" not in codes(output)


@pytest.mark.parametrize("at_end", [True, False])
def test_forward_over_the_limit_is_reported_with_a_container(at_end: bool) -> None:
    """T-1 (b): the 17th direct forward is left out, and with a container that is not silent."""
    forwards = [forward(plain_eml(f"F{index}")) for index in range(17)]
    container = part(SIMPLE)
    output = run(eml(*([*forwards, container] if at_end else [container, *forwards])))
    body = shown(output.markdown)
    assert body.count("## Attached message") == 16 and "Text of F16." not in body
    assert codes(output) == ["msg_embedded_limit_exceeded"] and "report.txt" in output.attachments
    # Exactly the limit, no container, and a file that only has the name of one: no warning.
    assert codes(run(eml(*forwards[:16], container))) == []
    other = part(b"other", "application/octet-stream", "winmail.dat")
    for raw in (eml(*forwards), eml(*forwards, other)):
        output = run(raw)
        assert codes(output) == [] and shown(output.markdown).count("## Attached message") == 16


def test_forward_too_deep_is_reported_with_a_container() -> None:
    raw = plain_eml("D4")
    for level in (3, 2, 1):
        raw = eml(forward(raw), subject=f"D{level}", body=f"Text of D{level}.")
    assert codes(run(eml(forward(raw)))) == []
    output = run(eml(forward(raw), part(SIMPLE)))
    assert codes(output) == ["msg_embedded_limit_exceeded"]
    assert "Text of D3." in shown(output.markdown) and "Text of D4." not in shown(output.markdown)


def test_container_only_in_a_forward_over_the_limit() -> None:
    """The container is found only when more messages are read than it allows, whatever comes of it."""
    branches = [
        forward(eml(*(forward(plain_eml(f"B{b}N{n}")) for n in range(9)), subject=f"B{b}")) for b in range(2)
    ]
    output = run(eml(*branches, forward(eml(part(SIMPLE), subject="Last"))))
    assert shown(output.markdown).count("## Attached message") == 16
    assert codes(output) == ["msg_embedded_limit_exceeded"]
    assert "winmail.dat" in output.attachments and "report.txt" in output.attachments


def nest(data: bytes, levels: int) -> bytes:
    for _ in range(levels):
        data = tnef(file("winmail.dat", data))
    return data


def signed_child(*parts: bytes) -> bytes:
    """An attached Outlook message that is only a signed MIME message with ``parts``."""
    signed = eml(*parts, body="Signed text.", subject="Signed")
    return tnef(
        message_class(b"IPM.Note.SMIME.MultipartSigned"), props({0x0037: "Signed"}),
        file("smime.p7m", signed[signed.index(b"Content-Type"):], {0x370E: "multipart/signed"}),
    )


@pytest.mark.parametrize(("levels", "expected"), [(1, True), (2, False)])
def test_depth_of_containers_counts_for_what_is_in_their_messages(levels: int, expected: bool) -> None:
    """T-2: containers 1 and 2, the signed message 3, and the message forwarded in it 4."""
    data = nest(tnef(embedded(signed_child(forward(plain_eml("Deep"))))), levels)
    output = run(eml(part(data)))
    body = shown(output.markdown)
    assert "Signed text." in body and ("Text of Deep." in body) is expected
    assert codes(output) == ([] if expected else ["msg_embedded_limit_exceeded"])


def test_depth_of_compound_messages_in_nested_containers() -> None:
    signed = eml(forward(plain_eml("Deep")), body="Signed text.")
    compound = build_msg(
        {0x001A: "IPM.Note.SMIME.MultipartSigned"}, drop=(0x1000,),
        attachments=[msg_attachment("smime.p7m", signed[signed.index(b"Content-Type"):], "multipart/signed")],
    )
    outer = build_msg(attachments=[msg_nested(msg_message(
        {0x001A: "IPM.Note.SMIME.MultipartSigned", 0x0037: "Signed"}, embedded=True,
        attachments=[msg_attachment("smime.p7m", signed[signed.index(b"Content-Type"):], "multipart/signed")],
    ))])
    for data, levels, expected in ((compound, 1, True), (compound, 2, False), (outer, 0, True), (outer, 1, False)):
        output = run(eml(part(nest(tnef(embedded(data)), levels))))
        body = shown(output.markdown)
        assert "Signed text." in body and ("Text of Deep." in body) is expected
        assert codes(output) == ([] if expected else ["msg_embedded_limit_exceeded"])


@pytest.mark.parametrize("names", ["ab", "ba", "aab", "bab"])
def test_equal_containers_at_different_depths_are_independent(names: str) -> None:
    """T-3: the same bytes give a file at depth 1, and none at depth 3, in any order."""
    data = nest(tnef(file("report.txt", b"report")), 1)
    shallow = eml(part(data), subject="Shallow")
    deep = eml(forward(eml(forward(eml(part(data), subject="D3")), subject="D2")), subject="D1")
    output = run(eml(*(forward({"a": shallow, "b": deep}[name]) for name in names)))
    assert output.attachments.count("report.txt") == names.count("a")
    assert codes(output) == ["msg_embedded_limit_exceeded"]
    # Each file follows its own container: the message, the part, the container in it, and the file.
    at = 0
    for name in names:
        expected = ["shallow.eml", "winmail.dat", "winmail.dat", "report.txt"] if name == "a" else ["d1.eml"]
        assert output.attachments[at : at + len(expected)] == expected
        at = next((i for i in range(at + 1, len(output.attachments)) if output.attachments[i].endswith("w.eml")
                   or output.attachments[i] == "d1.eml"), len(output.attachments))


def test_equal_containers_in_one_forward_are_independent() -> None:
    data = nest(tnef(file("report.txt", b"report")), 1)
    deep = forward(eml(forward(eml(part(data), subject="D3")), subject="D2"))
    for parts in ([part(data), deep], [deep, part(data)]):
        output = run(eml(forward(eml(*parts, subject="D1"))))
        assert output.attachments.count("report.txt") == 1
        found = output.attachments.index("report.txt")
        containers = [i for i, name in enumerate(output.attachments) if name == "winmail.dat"]
        # Both containers list the one in them, and only that of the message at depth 1 is read.
        assert len(containers) == 4 and found == containers[1 if parts[0] != deep else 3] + 1


# Large messages -------------------------------------------------------------------------


@pytest.mark.parametrize("lead", [b"", b"\r\n" * 33, b" \t\r\n" * 30_000, b"e\r\nJ  8\t+\r\nI"],
    ids=["none", "33 lines", "120 kB", "between"])
def test_large_container_after_white_space_is_not_stubbed(lead: bytes) -> None:
    """T-4: white space says nothing about the base64 that follows, however much there is."""
    big = random.Random(2).randbytes(300_000)
    data = tnef(props({0x1000: "Inner"}), file("big", big))
    wired = base64.encodebytes(data).replace(b"\n", b"\r\n")
    if lead.startswith(b"e"):
        assert wired.startswith(b"eJ8+I")
        wired = wired[5:]
    raw = eml(
        b'Content-Type: application/octet-stream; name="winmail.dat"\r\nContent-Transfer-Encoding: base64\r\n'
        b'Content-Disposition: attachment; filename="winmail.dat"\r\n\r\n' + lead + wired,
        body=None,
    )
    assert len(raw) > 240 * 1024
    for include_payloads in (False, True):
        output = convert_bytes(raw, options=ConvertOptions(), include_attachment_payloads=include_payloads)
        assert output.success and output.attachments == ["winmail.dat", "big"] and codes(output) == []
        assert shown(output.markdown).strip() == "Inner"
        assert front(output.markdown)["tnef"]["extracted_attachments"] == ["big"]
        assert [entry.payload for entry in output.attachment_parts] == ([data, big] if include_payloads else [])


# Objects ----------------------------------------------------------------------------------


@pytest.mark.parametrize("iid", [IID_ISTORAGE, bytes(16)], ids=["storage", "unknown"])
def test_object_that_is_no_message_is_never_read_as_one(iid: bytes) -> None:
    """T-5: the interface decides, whatever the method says."""
    for content in (child("X", body="OLE text."), properties({0x1000: "OLE text."}), build_msg({0x1000: "OLE text."})):
        output = run(eml(part(tnef(file("object", None, {0x3705: 5, 0x3701: obj(iid, content)})))))
        assert output.attachments == ["winmail.dat", "object"] and list(payloads(output)) == ["winmail.dat"]
        assert codes(output) == ["msg_ole_attachment_skipped"]
        assert "OLE text" not in shown(output.markdown) and "## Attached message" not in shown(output.markdown)


@pytest.mark.parametrize("values", [
    None, {0x3705: 1}, {0x3705: 0}, {0x3705: 1, 0x3701: b"property bytes"},
    {0x3705: 5, 0x3701: obj(IID_IMESSAGE, child("X", body="OLE text."))},
])
def test_ole_render_data_wins_over_the_method(values: dict[int, Any] | None) -> None:
    """T-5: nothing of what is declared as an OLE object is extracted or read."""
    output = run(eml(part(tnef(file("Drawing", b"ole bytes", values, kind=2), file("a.txt", b"a")))))
    assert output.attachments == ["winmail.dat", "Drawing", "a.txt"]
    assert list(payloads(output)) == ["winmail.dat", "a.txt"] and codes(output) == ["msg_ole_attachment_skipped"]
    assert front(output.markdown)["tnef"]["extracted_attachments"] == ["a.txt"]
    assert "OLE text" not in shown(output.markdown)


def test_attached_message_in_binary_data_is_still_read() -> None:
    for content in (properties({0x1000: "Bare text."}), build_msg({0x1000: "Bare text."}), child("B", body="Bare text.")):
        for attached in (file("m", content, {0x3705: 5}), file("m", None, {0x3705: 5, 0x3701: content})):
            output = run(eml(part(tnef(attached))))
            assert "Bare text." in shown(output.markdown) and codes(output) == []


# Kept containers and their names ----------------------------------------------------------


@pytest.mark.parametrize("inner", [SIMPLE, b"damaged"])
@pytest.mark.parametrize("levels", [0, 1])
def test_signature_image_never_removes_a_nested_container(inner: bytes, levels: int, tmp_path: Path) -> None:
    """T-6: the container in the container is the only copy of what could not be read from it."""
    html = '<p>Hello</p><div class="gmail_signature"><img src="cid:nested@x"><img src="cid:logo@x"></div>'
    data = tnef(
        file("inner.dat", inner, {0x3705: 1, 0x3712: "nested@x", 0x370E: "application/ms-tnef"}),
        image("logo.png", "logo@x"),
    )
    source = tmp_path / "mail.eml"
    source.write_bytes(eml(text(html, "text/html"), part(nest(data, levels)), body=None))
    extracted = ["report.txt"] if inner == SIMPLE else []
    names = ["winmail.dat"] * (levels + 1) + ["inner.dat", *extracted]
    assert convert(source, output=tmp_path / "flat.md").attachments == names
    bundle = convert_to_bundle(source, bundle_root=tmp_path / "out", source_handling="copy")
    assert bundle.markdown is not None
    assert inner in [path.read_bytes() for path in bundle.attachments]
    assert "logo.png" not in [path.name for path in bundle.attachments]
    assert front(bundle.markdown.read_text())["tnef"]["extracted_attachments"][levels:] == ["inner.dat", *extracted]


LINKS = ['<a href="https://example.org" title="OUTER"></a>', '<a href="https://example.org"></a>']


@pytest.mark.parametrize("html", [
    *LINKS, "<hr>", '<p>&nbsp;</p><a href="mailto:a@example.org"><span></span></a>',
    f"<html><head><title>T</title></head><body>{LINKS[1]}</body></html>",
])
def test_outer_link_without_text_wins(html: str) -> None:
    """T-7: what renders to something is a body of the message."""
    data = tnef(props({0x1013: b"<p>INNER</p>", 0x1000: "INNER"}), file("a.txt", b"a"))
    for raw in (eml(text(html, "text/html"), part(data), body=None),
                eml(text("<br>", "text/html"), text(html, "text/html"), text(" "), part(data), body=None)):
        output = run(raw)
        body = shown(output.markdown).strip()
        assert body and "INNER" not in body and front(output.markdown)["tnef"]["body_fallback"] == "none"
        assert ("https://example.org" in body) is ("https:" in html) and "a.txt" in output.attachments


@pytest.mark.parametrize("html", [
    "<a></a>", '<a href="javascript:x()"></a>', "<table><tr><td>&nbsp;</td></tr></table>", "<p>\u200b</p>",
    "<html><head><title>Only a title</title></head><body><br></body></html>",
    f'<div style="display:none">{LINKS[0]}</div>',
])
def test_outer_html_that_renders_to_nothing_does_not_win(html: str) -> None:
    output = run(eml(text(html, "text/html"), part(SIMPLE), body=None))
    assert shown(output.markdown).strip() == "Inner text."


# Bodies with the options in use -----------------------------------------------------------


@pytest.mark.parametrize("mark", ["\u00ad", "\u200e", "\u202e", "\u2066"])
def test_legacy_body_is_used_when_the_property_cleans_to_nothing(mark: str) -> None:
    """T-8: ``attBody`` comes before the text of the RTF, in the container and in a message in it."""
    body = (legacy_body(b"From attBody"), props({0x1000: mark * 3, 0x1009: RTF_TEXT}))
    output = run(eml(part(tnef(*body)), body=None))
    assert shown(output.markdown).strip() == "From attBody"
    assert front(output.markdown)["tnef"]["body_fallback"] == "plain"
    output = run(eml(part(tnef(embedded(tnef(*body))))))
    assert "From attBody" in shown(output.markdown) and "From RTF" not in shown(output.markdown)
    # Without either text the RTF is still read.
    output = run(eml(part(tnef(legacy_body(mark.encode("cp1252", "ignore")), body[1])), body=None))
    assert shown(output.markdown).strip() == "From RTF text"


def test_visible_property_still_comes_before_the_legacy_body() -> None:
    output = run(eml(part(tnef(legacy_body(b"From attBody"), props({0x1000: "From PR\u00adBODY"}))), body=None))
    assert shown(output.markdown).strip() == "From PRBODY"


HIDDEN = b"<p hidden>hide</p>"


@pytest.mark.parametrize("wrap", [embedded, lambda data: embedded(nest_message(data))])
def test_body_of_an_attached_message_follows_the_options(wrap: Any) -> None:
    """T-9: HTML that shows nothing makes way for the next body, as in the container itself."""
    for data, expected in (
        (tnef(props({0x1013: HIDDEN, 0x1009: RTF_HTML, 0x1000: "PLAIN"})), "From RTF HTML"),
        (tnef(props({0x1013: HIDDEN}), file("winmail.dat", tnef(props({0x1000: "Nested text."})))), "Nested text."),
        (tnef(props({0x1013: HIDDEN, 0x1000: "From PR_BODY"}), legacy_body(b"LEGACY")), "From PR_BODY"),
    ):
        raw = eml(part(tnef(wrap(data))))
        output = run(raw)
        assert expected in shown(output.markdown) and "hide" not in shown(output.markdown) and codes(output) == []
        body = shown(run(raw, strip_hidden_text=False).markdown)
        assert "hide" in body and expected not in body


def nest_message(data: bytes) -> bytes:
    return child("Around", embedded(data), body="Around text.")


def test_damaged_body_of_an_attached_message_leaves_a_notice() -> None:
    data = tnef(attribute(1, 0x00069003, b"\xff" * 9), message_class(b"IPM.Note"))
    output = run(eml(part(tnef(embedded(data)))))
    assert codes(output) == ["tnef_part_unreadable"] and output.diagnostics is not None
    assert "original bytes preserved in attachment `winmail.dat`]*" in shown(output.markdown)
    assert output.diagnostics["confidence"] == "low"


# Containers in other attached messages ------------------------------------------------------


def test_container_in_an_attached_compound_message(monkeypatch: pytest.MonkeyPatch) -> None:
    """T-10: the file readers of a compound message are no reason to pass a container over."""
    inner = tnef(props({0x1000: "Nested text."}), file("deep.txt", b"deep"), embedded(child("N", body="N text.")))
    attached = msg_attachment("winmail.dat", inner, "application/ms-tnef")
    for compound in (
        build_msg({0x0037: "C"}, drop=(0x1000,), attachments=[attached]),
        build_msg({0x0037: "C", 0x1013: HIDDEN}, drop=(0x1000,), attachments=[attached]),
    ):
        output = run(eml(part(tnef(embedded(compound), file("a.txt", b"a")))))
        assert payloads(output)["deep.txt"] == b"deep" and codes(output) == []
        assert output.attachments == ["winmail.dat", "a.txt", "winmail.dat", "deep.txt"]
        assert "Nested text." in shown(output.markdown) and "N text." in shown(output.markdown)
    # In a message attached to that one, where the one attached in the container is a level too deep.
    compound = build_msg({0x0037: "C"}, attachments=[msg_nested(msg_message(
        {0x0037: "D"}, embedded=True, attachments=[msg_attachment("win.dat", inner)],
    ))])
    output = run(eml(part(tnef(embedded(compound)))))
    assert output.attachments == ["winmail.dat", "win.dat", "deep.txt"]
    assert "Nested text." in shown(output.markdown) and "N text." not in shown(output.markdown)
    assert codes(output) == ["msg_embedded_limit_exceeded"]
    compound = build_msg({0x0037: "C"}, attachments=[attached])
    limit(monkeypatch, max_embedded_messages=1)
    output = run(eml(part(tnef(embedded(compound)))))
    assert codes(output) == ["msg_embedded_limit_exceeded"] and "N text." not in shown(output.markdown)
    assert "deep.txt" in output.attachments


def test_container_in_an_attached_compound_message_shares_every_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    def holding(data: bytes) -> bytes:
        return tnef(embedded(build_msg(attachments=[msg_attachment("winmail.dat", data, "application/ms-tnef")])))

    output = run(eml(part(holding(nest(SIMPLE, 2)))))  # The message 1, and containers 2, 3 and 4.
    assert codes(output) == ["msg_embedded_limit_exceeded"] and "report.txt" not in output.attachments
    assert codes(run(eml(part(holding(b"damaged"))))) == ["tnef_part_unreadable"]
    data = holding(tnef(file("big.bin", bytes(200_000))))
    limit(monkeypatch, max_total_bytes=len(data) * 2 + 100_000)
    output = run(eml(part(data)))
    assert codes(output) == ["tnef_budget_exceeded"] and "big.bin" not in output.attachments


@pytest.mark.parametrize("kind", ["message/rfc822", "message/global"])
def test_files_from_a_container_in_an_encoded_forward_are_listed(kind: str, tmp_path: Path) -> None:
    """T-10: the parts of such a message are in its attachment only, the files of its container are not."""
    inner = eml(part(SIMPLE), file_part("own.csv"), body=None, subject="F")
    raw = eml(encoded_forward(inner, kind), file_part("tail.csv"))
    output = run(raw)
    assert output.attachments == ["forward.eml", "report.txt", "tail.csv"]
    assert codes(output) == ["mime_defect"]  # For the encoding, which a message must not have.
    assert payloads(output) == {"forward.eml": inner, "report.txt": b"report bytes", "tail.csv": b"csv"}
    assert [entry.from_attached_message for entry in output.attachment_parts] == [False, True, False]
    assert "Inner text." in shown(output.markdown) and "tnef" not in front(output.markdown)
    source = tmp_path / "mail.eml"
    source.write_bytes(raw)
    assert convert(source, output=tmp_path / "flat.md").attachments == output.attachments
    bundle = convert_to_bundle(source, bundle_root=tmp_path / "out", source_handling="copy")
    assert [path.name for path in bundle.attachments] == output.attachments
    # Inside another forward, and beside an equal container of this message.
    output = run(eml(forward(eml(encoded_forward(inner, kind), subject="G")), part(SIMPLE)))
    assert output.attachments == ["g.eml", "report.txt", "winmail.dat", "report.txt"]
    assert front(output.markdown)["tnef"]["extracted_attachments"] == ["report-2.txt"]


def file_part(name: str) -> bytes:
    return part(b"csv", "text/csv", name)


# Names in front matter -----------------------------------------------------------------------


def bundled(raw: bytes, tmp_path: Path) -> tuple[dict[str, Any], dict[str, bytes], str]:
    source = tmp_path / "mail.eml"
    source.write_bytes(raw)
    bundle = convert_to_bundle(source, bundle_root=tmp_path / "out", source_handling="copy")
    assert bundle.success and bundle.markdown is not None and bundle.bundle is not None
    markdown = bundle.markdown.read_text()
    return front(markdown)["tnef"], {path.name: path.read_bytes() for path in bundle.attachments}, shown(markdown)


def test_equal_files_keep_their_own_names(tmp_path: Path) -> None:
    """T-11: an equal file that comes first is not the one from the container."""
    data = tnef(file("a.txt", b"same", {0x370E: "text/csv"}))
    raw = eml(part(b"same", "text/csv", "a.txt"), part(data), part(b"same", "text/csv", "a.txt"))
    info, files, _body = bundled(raw, tmp_path)
    assert list(files) == ["a.txt", "winmail.dat", "a-2.txt", "a-3.txt"]
    assert info["extracted_attachments"] == ["a-2.txt"] and info["attachment"] == "winmail.dat"
    assert front(run(raw).markdown)["tnef"]["extracted_attachments"] == ["a-2.txt"]


def test_equal_containers_keep_their_own_names(tmp_path: Path) -> None:
    """T-11: the same container in another one and beside it."""
    inner = tnef(file("x.txt", b"x"))
    outer = tnef(file("winmail.dat", inner, {0x370E: "application/ms-tnef"}))
    info, files, _body = bundled(eml(part(outer), part(inner)), tmp_path)
    assert files == {"winmail.dat": outer, "winmail-2.dat": inner, "x.txt": b"x", "winmail-3.dat": inner, "x-2.txt": b"x"}
    assert info["containers"] == ["winmail.dat", "winmail-3.dat"]
    assert info["extracted_attachments"] == ["winmail-2.dat", "x.txt", "x-2.txt"]


def test_equal_files_keep_their_own_names_after_an_image_is_removed(tmp_path: Path) -> None:
    html = '<p>Hello</p><div class="gmail_signature"><img src="cid:logo@x"></div>'
    data = tnef(image("logo.png", "logo@x"), file("logo.png", PNG, {0x370E: "image/png"}))
    raw = eml(text(html, "text/html"), part(PNG, "image/png", "logo.png"), part(data), body=None)
    info, files, _body = bundled(raw, tmp_path)
    assert files == {"logo.png": PNG, "winmail.dat": data, "logo-2.png": PNG}
    assert info["extracted_attachments"] == ["logo-2.png"]


@pytest.mark.parametrize("colliding", [False, True])
@pytest.mark.parametrize("strip", [False, True])
def test_names_in_front_matter_are_those_of_the_files(colliding: bool, strip: bool, tmp_path: Path) -> None:
    """T-12: a soft hyphen is part of the name of a file, so it is part of the name given for it."""
    data = tnef(file(None, b"ab", {0x3707: "a\u00adb.txt"}))
    container = (
        b"Content-Type: application/ms-tnef\r\nContent-Transfer-Encoding: base64\r\n"
        b"Content-Disposition: attachment; filename*=utf-8''win%C2%ADmail.dat\r\n\r\n" + base64.encodebytes(data)
    )
    others = [part(b"other", "text/csv", "winmail.dat"), part(b"other", "text/csv", "ab.txt")] if colliding else []
    raw = eml(*others, container)
    source = tmp_path / "mail.eml"
    source.write_bytes(raw)
    options = ConvertOptions(strip_hidden_text=strip)
    assert convert(source, output=tmp_path / "flat.md", options=options).success
    bundle = convert_to_bundle(source, bundle_root=tmp_path / "out", source_handling="copy", options=options)
    assert bundle.markdown is not None
    written = {path.name: path.read_bytes() for path in bundle.attachments}
    assert written["win\u00admail.dat"] == data and written["a\u00adb.txt"] == b"ab"
    for markdown in (tmp_path / "flat.md", bundle.markdown):
        matter = front(markdown.read_text())
        assert matter["tnef"]["attachment"] == "win\u00admail.dat" in matter["attachments"]
        assert matter["tnef"]["extracted_attachments"] == ["a\u00adb.txt"] and "a\u00adb.txt" in matter["attachments"]
    # A notice has no hidden characters, and no name that no file has.
    (tmp_path / "damaged").mkdir()
    damaged = container.replace(base64.encodebytes(data), b"AAAA\r\n")
    _info, _files, body = bundled(eml(damaged, body=None), tmp_path / "damaged")
    assert body.strip() == "*[Unreadable Outlook TNEF content omitted]*"


# Warnings and notices ------------------------------------------------------------------------


@pytest.mark.parametrize("wrap", [
    lambda data: forward(eml(part(data), body=None, subject="F")),
    lambda data: forward(eml(forward(eml(part(data), body=None, subject="F")), subject="G")),
    lambda data: part(tnef(embedded(data))),
])
@pytest.mark.parametrize("text_body", [None, "From PR_BODY"])
def test_damage_found_while_an_attached_message_is_shown_is_reported(wrap: Any, text_body: str | None) -> None:
    """T-13: with a notice, and with another body in its place."""
    values: dict[int, Any] = {0x1009: b"broken rtf"} | ({} if text_body is None else {0x1000: text_body})
    attached = wrap(tnef(props(values)))
    output = run(eml(attached, attached))
    assert codes(output) == ["msg_rtf_unreadable"] and output.diagnostics is not None
    body = shown(output.markdown)
    assert body.count("content omitted" if text_body is None else text_body) == 2
    assert output.diagnostics["state"] == ("review_recommended" if text_body is None else "degraded")
    assert output.diagnostics["confidence"] == ("low" if text_body is None else "medium")
    # Once, also when the message itself has the same damage.
    assert codes(run(eml(attached, part(tnef(props(values))), body=None))) == ["msg_rtf_unreadable"]


BARE_NOTICE = "*[Unreadable Outlook TNEF content omitted]*"
FULL_NOTICE = "*[Unreadable Outlook TNEF content omitted; original bytes preserved in attachment `{}`]*"


@pytest.mark.parametrize("forwarded", [False, True])
def test_notice_claims_no_copy_when_the_only_one_is_deleted(forwarded: bool, tmp_path: Path) -> None:
    """T-14: flat output writes no attachment, and ``delete_eml`` removes the source."""
    raw = eml(part(b"damaged"), body=None)
    if forwarded:
        raw = eml(forward(eml(part(b"damaged"), body=None, subject="F")), body=None)
    full = FULL_NOTICE.format("f.eml" if forwarded else "winmail.dat")
    source = tmp_path / "mail.eml"
    for options, notice in (
        (ConvertOptions(), full), (ConvertOptions(delete_eml=True, dry_run=True), full),
        (ConvertOptions(delete_eml=True), BARE_NOTICE),
    ):
        source.write_bytes(raw)
        result, markdown = convert_with_markdown(source, output=tmp_path / "flat.md", options=options)
        assert result.success and markdown is not None and source.exists() is (notice == full)
        assert notice in markdown and ("preserved in attachment" in markdown) is (notice == full)
    source.write_bytes(raw)
    bundle = convert_to_bundle(
        source, bundle_root=tmp_path / "out", source_handling="delete", options=ConvertOptions(delete_eml=True),
    )
    assert bundle.markdown is not None and full in bundle.markdown.read_text() and not source.exists()


# Framing ---------------------------------------------------------------------------------------


def test_stream_without_attributes_is_unreadable() -> None:
    """T-15: a signature and a key hold nothing that could have been left out on purpose."""
    with pytest.raises(TnefFormatError):
        read(tnef())
    output = run(eml(part(tnef()), body=None))
    assert codes(output) == ["tnef_unreadable"] and payloads(output) == {"winmail.dat": tnef()}
    assert front(output.markdown)["tnef"]["readable"] is False and "content omitted" in shown(output.markdown)


def assert_part_unreadable(stream: bytes) -> None:
    with pytest.raises(TnefFormatError):
        PropertyStream(memoryview(stream), CompoundBudget())
    data = tnef(
        attribute(1, 0x00069003, stream), legacy_body(b"Legacy text"),
        file("a.txt", b"a") + attribute(2, 0x00069005, stream), embedded(stream),
    )
    output = run(eml(part(data), body=None))
    assert codes(output) == ["tnef_part_unreadable"] and shown(output.markdown).strip() == "Legacy text"
    assert payloads(output) == {"winmail.dat": data, "a.txt": b"a"}


@pytest.mark.parametrize("tail", [b"\0", b"\0\0\0", b"\0\0\0\0", b"garbage"])
@pytest.mark.parametrize("values", [{}, {0x1000: "Text"}, {0x1000: "Text", 0x0017: 1}])
def test_bytes_after_the_last_property(values: dict[int, Any], tail: bytes) -> None:
    """T-15: the declared properties must be all there is."""
    assert_part_unreadable(properties(values) + tail)


def test_padding_of_the_last_value_can_be_missing() -> None:
    """T-15: the one exception, pinned here and in the contract."""
    for size in range(1, 5):
        value = b"x" * size
        whole = properties({0x0017: 7, 0x1013: value})
        for missing in range(-size % 4 + 1):
            stream = PropertyStream(memoryview(whole[: len(whole) - missing]), CompoundBudget())
            assert stream.binary(0x1013) == value and stream.number(0x0017) == 7
        with pytest.raises(TnefFormatError):  # Never a byte of the value itself.
            PropertyStream(memoryview(whole[: len(whole) - (-size % 4) - 1]), CompoundBudget())
    # Not before another property.
    with pytest.raises(TnefFormatError):
        whole = properties({0x1013: b"x", 0x0017: 7})
        PropertyStream(memoryview(whole.replace(b"x\0\0\0", b"x")), CompoundBudget())


@pytest.mark.parametrize("name", [b"abc", b"\x00\xd8\0\0", b"a\0\x00\xdc\0\0", b"\0"])
def test_malformed_name_of_a_property(name: bytes) -> None:
    """T-15: an odd length, and halves of a surrogate pair."""
    head = struct.pack("<IHH", 1, 0x0003, 0x8001) + bytes(16) + struct.pack("<I", 1)
    assert_part_unreadable(head + sized(name) + struct.pack("<i", 1))
    for good in ("Keywords\0", "", "\U0001f600\0"):
        PropertyStream(memoryview(head + sized(good.encode("utf-16-le")) + struct.pack("<i", 1)), CompoundBudget())


# Round 2 delta review regressions (T-R2-1..T-R2-6).


def test_shared_limit_activates_before_excess_recursive_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    """T-R2-1: forwards must not be parsed past 16 and then re-parsed."""
    from dead_letter.core import mime as mime_mod

    orig = mime_mod.parse_eml_bytes
    calls = 0

    def counted(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        return orig(*args, **kwargs)

    monkeypatch.setattr(mime_mod, "parse_eml_bytes", counted)
    branches = [
        forward(eml(*(forward(eml(subject=f"B{i}{j}")) for j in range(9)), subject=f"A{i}"))
        for i in range(2)
    ]
    output = run(eml(part(SIMPLE), *branches))
    assert "msg_embedded_limit_exceeded" in codes(output)
    assert shown(output.markdown).count("## Attached message") == 16
    # Exactly 16 admitted recursive forward parses (no 36-parse double pass).
    assert calls == 16


def test_over_limit_encoded_forward_still_activates_limit_and_lists_direct_container_files() -> None:
    """T-R2-2: an encoded 17th forward with the only container emits limit warning and lists its files."""
    encoded_last = part(eml(part(SIMPLE), subject="Last"), "message/rfc822", "last.eml")
    raw = eml(*(forward(eml(body=f"F{i}", subject=f"F{i}")) for i in range(16)), encoded_last)
    output = run(raw)
    assert "msg_embedded_limit_exceeded" in codes(output)
    assert "report.txt" in output.attachments
    assert shown(output.markdown).count("## Attached message") == 16


def test_non_message_object_and_ole_render_kind_beat_conflicting_methods() -> None:
    """T-R2-3: IID_ISTORAGE object with method 1 and OLE render data with method 2 stay OLE."""
    data = tnef(file("winmail.dat", SIMPLE, {0x3705: 1, 0x3701: obj(IID_ISTORAGE, b"x")}))
    output = run(eml(part(data)))
    assert "msg_ole_attachment_skipped" in codes(output)
    assert "report.txt" not in output.attachments
    assert payloads(output) == {"winmail.dat": data}

    ref_ole = tnef(file("link.doc", None, {0x3705: 2, 0x370D: r"\\server\share\link.doc"}, kind=2))
    ref_output = run(eml(part(ref_ole)))
    assert codes(ref_output) == ["msg_ole_attachment_skipped"]


def test_hidden_only_html_in_embedded_smime_falls_back_to_signed_body_under_strip_hidden() -> None:
    """T-R2-4: hidden-only MAPI HTML falls back to clear-signed S/MIME when strip_hidden_text=True."""
    signed_mime = (
        b'Content-Type: multipart/signed; protocol="application/pkcs7-signature"; boundary="s"\r\n\r\n'
        b'--s\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nSigned text.\r\n'
        b'--s\r\nContent-Type: application/pkcs7-signature\r\n\r\nsig\r\n--s--\r\n'
    )
    smime_child = tnef(
        message_class(b"IPM.Note.SMIME.MultipartSigned"),
        props({0x0037: "Signed", 0x0C1A: "Sender of Signed", 0x1013: b"<p hidden>secret</p>"}),
        file("smime.p7m", signed_mime, {0x370E: "multipart/signed"}),
    )
    raw = eml(part(tnef(embedded(smime_child))))
    stripped = run(raw, strip_hidden_text=True)
    assert "Signed text." in shown(stripped.markdown)
    assert "secret" not in shown(stripped.markdown)
    unstripped = run(raw, strip_hidden_text=False)
    assert "secret" in shown(unstripped.markdown)
    assert "Signed text." not in shown(unstripped.markdown)


def test_unreadable_nested_container_emits_omission_notice_and_low_confidence() -> None:
    """T-R2-6: unreadable nested TNEF container with empty body emits omission notice and review_recommended."""
    data = tnef(file("inner.dat", b"damaged", {0x370E: "application/ms-tnef"}))
    output = run(eml(part(data), body=None))
    assert "tnef_part_unreadable" in codes(output)
    assert "Unreadable Outlook TNEF content omitted" in shown(output.markdown)
    assert "inner.dat" in shown(output.markdown)
    assert output.diagnostics is not None
    assert output.diagnostics["confidence"] == "low"
    assert output.diagnostics["state"] == "review_recommended"

    empty_nested = tnef(file("empty.dat", tnef(), {0x370E: "application/ms-tnef"}))
    empty_out = run(eml(part(empty_nested), body=None))
    assert "Unreadable Outlook TNEF content omitted" in shown(empty_out.markdown)
    assert empty_out.diagnostics is not None and empty_out.diagnostics["state"] == "review_recommended"

