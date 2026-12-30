from __future__ import annotations

from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest
from hypothesis import given, settings, strategies as st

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
    png_b64 = "iVBORw0KGgo="
    raw = [
        {
            "filename": "logo.png",
            "content-id": "<image1>",
            "mail_content_type": "image/png",
            "payload": png_b64,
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

    assert data_uris == {"image1": f"data:image/png;base64,{png_b64}"}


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
        ("in\u200bvoice\u2060.pdf", "invoice.pdf"),
        ("pay\u2061\u2062\u2063\u2064load.pdf", "payload.pdf"),
        ("\ufeffreport\u034f.txt", "report.txt"),
        ("a\ufe00\ufe0db\U000e0100\U000e01ef.txt", "ab.txt"),
        ("a\ufe0f\ufe0eb.txt", "ab.txt"),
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


def _base_sanitize_attachment_filename(raw_name: object, *, fallback: str = "attachment") -> str:
    """Copy of the sanitizer before the length bound covered the device prefix."""
    import re

    from dead_letter.core.attachments import (
        _DRIVE_PREFIX_RE,
        _RESERVED_DEVICE_STEMS,
        _UNSAFE_FILENAME_CHARS_RE,
    )

    name = str(raw_name or "").strip()
    if not name:
        return ""
    parts = [part for part in re.split(r"[\\/]+", name) if part not in {"", ".", ".."}]
    if not parts:
        return fallback
    name = _DRIVE_PREFIX_RE.sub("", parts[-1])
    name = _UNSAFE_FILENAME_CHARS_RE.sub("_", name).lstrip(" ").rstrip(". ")
    if not name:
        return fallback
    if len(name.encode("utf-8")) > 240:
        path = PurePosixPath(name)
        stem = path.stem.encode("utf-8")
        suffix = path.suffix.encode("utf-8")[:240 - len(path.stem[0].encode("utf-8"))].decode("utf-8", "ignore")
        name = stem[:240 - len(suffix.encode("utf-8"))].decode("utf-8", "ignore") + suffix
        name = name.rstrip(". ")
        if not name:
            return fallback
    if name.split(".", 1)[0].rstrip(" ").upper() in _RESERVED_DEVICE_STEMS:
        name = f"_{name}"
    return name


@pytest.mark.parametrize(
    "raw",
    [
        "NUL." + "a" * 236,
        "CON." + "\u00e9" * 118,
        "nul." + "b" * 250,
        "COM1 ." + "c" * 300,
        "AUX" + "." + "\u65e5" * 79,
        "PRN" + " " * 237,
        "LPT1." + "\U0001f389" * 59,
    ],
)
def test_reserved_long_names_stay_within_the_byte_bound(raw: str) -> None:
    name = _sanitize_attachment_filename(raw)
    _assert_safe_name(name)
    assert len(name.encode("utf-8")) <= 240


_LONG_NAME_ALPHABET = st.sampled_from(["a", "Z", "\u00e9", "\u65e5", "\U0001f389", ".", " ", "_", "-", ":"])
_FILENAME_HEADS = st.sampled_from(
    ["", "CON", "nul", "Aux ", "COM1", "lpt\u00b9", "CONIN$", "conout$", "report", "C:", "dir/"]
)
_FILENAME_TAILS = st.sampled_from(
    ["", ".", ". ", ".txt", ".tar.gz", ".\u00e9\u00e9", "." + "x" * 238, "." + "y" * 260, "." + "\u65e5" * 90]
)
_GENERATED_NAMES = st.one_of(
    st.text(),
    st.builds(
        lambda head, body, tail: head + body + tail,
        _FILENAME_HEADS,
        st.text(alphabet=_LONG_NAME_ALPHABET, max_size=300),
        _FILENAME_TAILS,
    ),
    st.builds(
        lambda head, count, char, tail: head + "." + char * count + tail,
        _FILENAME_HEADS,
        st.integers(min_value=50, max_value=260),
        _LONG_NAME_ALPHABET,
        _FILENAME_TAILS,
    ),
)


@settings(max_examples=500)
@given(_GENERATED_NAMES)
def test_sanitized_names_keep_every_guarantee_within_240_bytes(raw: str) -> None:
    name = _sanitize_attachment_filename(raw)
    base = _base_sanitize_attachment_filename(raw)
    if not raw.strip():
        assert name == ""
        return
    _assert_safe_name(name)
    encoded = name.encode("utf-8")
    assert len(encoded) <= 240
    # Never half a character: every character is one the input could produce.
    assert "\ufffd" not in name or "\ufffd" in raw
    assert encoded.decode("utf-8") == name
    if len(base.encode("utf-8")) <= 240:
        # Wherever the earlier result already fit, nothing changes.
        assert name == base
    else:
        # Only a prefixed device stem went over; the extension it kept stays
        # unless the extension alone leaves no room for the prefix.
        assert base.startswith("_") and name.startswith("_")
        suffix = PurePosixPath(base).suffix
        if len(suffix.encode("utf-8")) <= 238:
            assert name.endswith(suffix)
