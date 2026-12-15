from __future__ import annotations

from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest
from hypothesis import given, strategies as st

from dead_letter.core.attachments import (
    _sanitize_attachment_filename,
    collect_attachment_parts,
    collect_attachment_names,
    collect_inline_cid_data_uris,
    collect_inline_cid_map,
)


def test_collect_attachment_names_filters_missing_values() -> None:
    raw = [
        {"filename": "agenda.pdf"},
        {"filename": ""},
        {},
        {"filename": "notes.txt"},
    ]

    names = collect_attachment_names(raw)

    assert names == ["agenda.pdf", "notes.txt"]


def test_collect_inline_cid_map_normalizes_content_id() -> None:
    raw = [
        {"filename": "logo.png", "content-id": "<image1>"},
        {"filename": "chart.png", "content-id": "image2"},
        {"filename": "x.txt", "content-id": ""},
    ]

    cid_map = collect_inline_cid_map(raw)

    assert cid_map == {"image1": "logo.png", "image2": "chart.png"}


def test_collect_inline_cid_data_uris_builds_data_uri_map() -> None:
    raw = [
        {
            "filename": "logo.png",
            "content-id": "<image1>",
            "mail_content_type": "image/png",
            "payload": "AAAA",
            "content_transfer_encoding": "base64",
        },
        {
            "filename": "skip.txt",
            "content-id": "",
            "mail_content_type": "text/plain",
            "payload": "ZGF0YQ==",
            "content_transfer_encoding": "base64",
        },
    ]

    data_uris = collect_inline_cid_data_uris(raw)

    assert data_uris == {"image1": "data:image/png;base64,AAAA"}


def test_attachment_filename_helpers_strip_directory_segments() -> None:
    raw = [
        {"filename": "../../agenda.pdf"},
        {"filename": r"..\..\logo.png", "content-id": "<image1>"},
        {
            "filename": "nested/report.txt",
            "payload": "hello",
            "content_transfer_encoding": "7bit",
            "mail_content_type": "text/plain",
        },
    ]

    names = collect_attachment_names(raw)
    cid_map = collect_inline_cid_map(raw)
    parts = collect_attachment_parts(raw)

    assert names == ["agenda.pdf", "logo.png", "report.txt"]
    assert cid_map == {"image1": "logo.png"}
    assert [part.filename for part in parts] == ["report.txt"]


def test_collect_attachment_parts_falls_back_for_unknown_charset() -> None:
    raw = [
        {
            "filename": "note.txt",
            "payload": "hello",
            "content_transfer_encoding": "7bit",
            "charset": "x-unknown",
            "mail_content_type": "text/plain",
        },
    ]

    parts = collect_attachment_parts(raw)

    assert len(parts) == 1
    assert parts[0].filename == "note.txt"
    assert parts[0].payload == b"hello"


# Characters Windows rejects in a file name, plus every control character.
_WINDOWS_FORBIDDEN = set('<>:"|?*') | {chr(c) for c in range(0x20)} | {chr(c) for c in range(0x7F, 0xA0)}
# Line/paragraph separators and bidirectional controls, which can disguise an
# extension, and Unicode Tag characters, which can carry invisible text.
_FORBIDDEN_FORMAT_CHARS = {"\u2028", "\u2029", "\u061c", "\u200e", "\u200f"} | {
    chr(c) for c in (*range(0x202A, 0x202F), *range(0x2066, 0x206A), *range(0xE0000, 0xE0080))
}
_WINDOWS_FORBIDDEN |= _FORBIDDEN_FORMAT_CHARS
_RESERVED_STEMS = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {
    f"{device}{digit}" for device in ("COM", "LPT") for digit in "0123456789\u00b9\u00b2\u00b3"
}
_ATTACHMENTS_DIR = PureWindowsPath(r"C:\cabinet\m\attachments")

HOSTILE_NAMES = [
    "D:payload.exe",
    "d:payload.exe",
    "C:",
    "C:\\Windows\\System32\\evil.dll",
    "C:/Windows/evil.dll",
    "\\\\server\\share\\x.txt",
    "\\\\?\\C:\\x.txt",
    "\\\\.\\PhysicalDrive0",
    "report.pdf:hidden",
    "report.pdf::$DATA",
    "<img1@example.com>",
    'quote"d|pipe?star*.txt',
    "line\nbreak.txt",
    "tab\tname.txt",
    "bell\x07.txt",
    "nul\x00byte.txt",
    "del\x7f.txt",
    "c1\x85next.txt",
    "a\u202egnp.exe",
    "line\u2028sep.txt",
    "para\u2029sep.txt",
    "\u2066isolate\u2069.txt",
    "mark\u200e\u200f\u061c.txt",
    "invoice\U000e0069\U000e0067\U000e006e.pdf",
    "\U000e0000\U000e007f.txt",
    "\U000e0041",
    "trailing.",
    "trailing dots...",
    "trailing space.txt ",
    "trailing.txt . . ",
    "   leading.txt",
    "...",
    ". .",
    "CON",
    "con.txt",
    "Con .txt",
    "NUL.tar.gz",
    "aux",
    "PRN.",
    "COM1.log",
    "lpt9",
    "COM0",
    "COM\u00b9.txt",
    "lpt\u00b3",
    "CONIN$",
    "conout$.txt",
    "../../CON",
    "a/b/..",
    "..",
    "/",
    ":",
    "<>:\"|?*",
]


def _assert_safe_name(name: str) -> None:
    assert name, "a sanitized name must never be empty"
    assert not (set(name) & _WINDOWS_FORBIDDEN), name
    assert "/" not in name and "\\" not in name
    assert name not in {".", ".."}
    assert not name.endswith((".", " ")) and not name.startswith(" ")
    assert name.split(".", 1)[0].rstrip(" ").upper() not in _RESERVED_STEMS
    for root in (_ATTACHMENTS_DIR, PurePosixPath("/cabinet/m/attachments")):
        joined = root / name
        assert joined.parent == root and joined.name == name
        assert not PureWindowsPath(name).drive and not PureWindowsPath(name).root


@pytest.mark.parametrize("raw", HOSTILE_NAMES)
def test_sanitize_attachment_filename_neutralizes_hostile_names(raw: str) -> None:
    _assert_safe_name(_sanitize_attachment_filename(raw))


@given(st.text())
def test_sanitize_attachment_filename_property_stays_inside_attachments_dir(raw: str) -> None:
    name = _sanitize_attachment_filename(raw)
    if raw.strip():
        _assert_safe_name(name)
    else:
        assert name == ""


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("D:payload.exe", "payload.exe"),
        ("report.pdf:hidden", "report.pdf_hidden"),
        ("<img1@example.com>", "_img1@example.com_"),
        ("line\nbreak.txt", "line_break.txt"),
        ("trailing dots...", "trailing dots"),
        ("trailing space.txt ", "trailing space.txt"),
        ("con.txt", "_con.txt"),
        ("NUL.tar.gz", "_NUL.tar.gz"),
        ("COM\u00b9.txt", "_COM\u00b9.txt"),
        ("CONOUT$", "_CONOUT$"),
        ("a\u202egnp.exe", "a_gnp.exe"),
        ("line\u2028sep.txt", "line_sep.txt"),
        ("\u202aembed\u202c.pdf", "_embed_.pdf"),
        ("invoice\U000e0069\U000e0067.pdf", "invoice__.pdf"),
        ("\U000e0000tag\U000e007f.txt", "_tag_.txt"),
        ("flag\U0001f3f4\U000e0067\U000e007f.png", "flag\U0001f3f4__.png"),
        ("...", "attachment"),
        ("C:", "attachment"),
        # Lookalikes of reserved names are ordinary names.
        ("CONSOLE.txt", "CONSOLE.txt"),
        ("COM10.txt", "COM10.txt"),
        ("auxiliary", "auxiliary"),
    ],
)
def test_sanitize_attachment_filename_examples(raw: str, expected: str) -> None:
    assert _sanitize_attachment_filename(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "agenda.pdf",
        "résumé final.pdf",
        "日本語の資料.xlsx",
        "Ελληνικά.docx",
        "отчёт (1).txt",
        "emoji-🎉.png",
        ".hidden",
        "archive.tar.gz",
        "a&b#c%d.txt",
        # Zero-width joiner, non-joiner and variation selectors are legal and kept.
        "family-\U0001f468\u200d\U0001f469\u200d\U0001f467.png",
        "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645.txt",
        "heart-\u2764\ufe0f.png",
        "\u05e9\u05dc\u05d5\u05dd.pdf",
        "soft\u00adhyphen.txt",
    ],
)
def test_sanitize_attachment_filename_keeps_legal_names(raw: str) -> None:
    assert _sanitize_attachment_filename(raw) == raw


def test_unsafe_characters_are_replaced_not_removed() -> None:
    # Replacement keeps "ab:c.txt" apart from an attachment that is really "abc.txt".
    assert _sanitize_attachment_filename("ab:c.txt") == "ab_c.txt"
    assert _sanitize_attachment_filename("ab\x00c.txt") == "ab_c.txt"
    assert _sanitize_attachment_filename("abc.txt") == "abc.txt"


def test_sanitized_name_is_shared_by_names_cid_map_and_parts() -> None:
    raw = [
        {
            "filename": "<img1@example.com>",
            "content-id": "<img1@example.com>",
            "payload": "eA==",
            "content_transfer_encoding": "base64",
            "mail_content_type": "image/png",
        },
    ]

    assert collect_attachment_names(raw) == ["_img1@example.com_"]
    assert collect_inline_cid_map(raw) == {"img1@example.com": "_img1@example.com_"}
    assert [part.filename for part in collect_attachment_parts(raw)] == ["_img1@example.com_"]



@pytest.mark.parametrize("strip_hidden_text", [True, False])
def test_tag_characters_in_attachment_name_never_reach_front_matter_or_disk(
    tmp_path: Path, strip_hidden_text: bool
) -> None:
    from email.message import EmailMessage

    import yaml

    from dead_letter.core import ConvertOptions, convert, convert_to_bundle

    message = EmailMessage()
    message["From"] = "sender@example.test"
    message["Subject"] = "Invoice"
    message.set_content("See attached.")
    message.add_attachment(
        b"%PDF-1.4", maintype="application", subtype="pdf", filename="invoice\U000e0069\U000e0067.pdf"
    )
    source = tmp_path / "invoice.eml"
    source.write_bytes(bytes(message))
    options = ConvertOptions(strip_hidden_text=strip_hidden_text)

    result = convert(source, output=tmp_path / "invoice.md", options=options)
    assert result.success, result.error
    front = yaml.safe_load((tmp_path / "invoice.md").read_text(encoding="utf-8").split("---", 2)[1])
    assert front["attachments"] == ["invoice__.pdf"]

    bundle = convert_to_bundle(source, bundle_root=tmp_path / "bundles", source_handling="copy", options=options)
    assert bundle.success, bundle.error
    assert [path.name for path in bundle.attachments] == ["invoice__.pdf"]
