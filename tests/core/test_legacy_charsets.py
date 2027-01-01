"""Legacy mail charsets: declared right, declared wrong, and cleanup after decoding."""

from __future__ import annotations

import base64
from pathlib import Path

import pytest

from dead_letter.core import convert
from dead_letter.core.mime import parse_eml_bytes
from dead_letter.core.types import ConvertOptions, ThreadMode


def _eml(content_type: str, body: bytes, *, encoding: str = "7bit", subject: bytes = b"Plan") -> bytes:
    return (
        b"From: Bob <bob@example.test>\r\nTo: Alice <alice@example.test>\r\nSubject: " + subject + b"\r\n"
        b"MIME-Version: 1.0\r\nContent-Type: " + content_type.encode() + b"\r\n"
        b"Content-Transfer-Encoding: " + encoding.encode() + b"\r\n\r\n" + body + b"\r\n"
    )


def _convert(raw: bytes, tmp_path: Path, **options: object) -> tuple[str, str]:
    source = tmp_path / "message.eml"
    source.write_bytes(raw)
    output = tmp_path / "message.md"
    result = convert(source, output=output, options=ConvertOptions(**options))  # type: ignore[arg-type]
    assert result.success, result.error
    front_matter, _, rendered = output.read_text(encoding="utf-8")[4:].partition("---\n")
    output.unlink()  # A second conversion would pick another name.
    return front_matter, rendered.strip()


def _wire(data: bytes, encoding: str) -> bytes:
    return base64.encodebytes(data) if encoding == "base64" else data


# --- ISO-2022-JP --------------------------------------------------------------

JAPANESE = "日本語の本文です。"


@pytest.mark.parametrize("encoding", ["7bit", "base64"])
@pytest.mark.parametrize("subtype", ["plain", "html"])
def test_iso_2022_jp_body(subtype: str, encoding: str, tmp_path: Path) -> None:
    text = f"<p>{JAPANESE}</p>" if subtype == "html" else JAPANESE
    data = text.encode("iso-2022-jp")
    assert b"\x1b$B" in data and b"\x1b(B" in data
    raw = _eml(f"text/{subtype}; charset=ISO-2022-JP", _wire(data, encoding), encoding=encoding)

    _front_matter, body = _convert(raw, tmp_path)

    assert body == JAPANESE


def test_iso_2022_jp_subject_and_attachment_name(tmp_path: Path) -> None:
    def word(text: str) -> bytes:
        return b"=?ISO-2022-JP?B?" + base64.b64encode(text.encode("iso-2022-jp")) + b"?="

    body = (
        b"--b\r\nContent-Type: text/plain; charset=iso-2022-jp\r\n\r\n" + JAPANESE.encode("iso-2022-jp")
        + b'\r\n--b\r\nContent-Type: text/csv; name="' + word("資料.csv") + b'"\r\n'
        b'Content-Disposition: attachment; filename="' + word("資料.csv") + b'"\r\n\r\na,b\r\n--b--'
    )
    raw = _eml("multipart/mixed; boundary=b", body, subject=word("会議の資料"))

    parsed = parse_eml_bytes(raw, source="a.eml")
    assert parsed.subject == "会議の資料"
    assert parsed.attachments == ["資料.csv"]
    front_matter, rendered = _convert(raw, tmp_path)
    assert "subject: 会議の資料\n" in front_matter
    assert "資料.csv" in front_matter
    assert rendered == JAPANESE


def test_iso_2022_jp_reply_is_split(tmp_path: Path) -> None:
    line = "2026/03/05 10:23、Alice <alice@example.test>のメール:"
    text = f"了解しました。\r\n\r\n{line}\r\n\r\n> 明日の予定は？"
    raw = _eml("text/plain; charset=iso-2022-jp; format=flowed", text.encode("iso-2022-jp"))

    assert _convert(raw, tmp_path)[1] == "了解しました。"
    assert _convert(raw, tmp_path, thread_mode=ThreadMode.STRUCTURED)[1] == (
        "了解しました。\n\n## From Alice <alice@example.test> (2026/03/05 10:23)\n\n明日の予定は？"
    )


# --- UTF-7 --------------------------------------------------------------------


@pytest.mark.parametrize("label", ["utf-7", "UTF-7", "unicode-1-1-utf-7"])
def test_utf_7_plain_body(label: str, tmp_path: Path) -> None:
    raw = _eml(f"text/plain; charset={label}", b"Caf+AOk- 1 +- 1 +ZeVnLIqe-")

    assert _convert(raw, tmp_path)[1] == "Café 1 + 1 日本語"


UNICODE_TAGS = "\U000e0061\U000e0062\U000e0063"
UTF_7_HTML = (
    b"<p>Visible +AOk-</p>"
    b"+ADw-script+AD4-SCRIPT_PAYLOAD+ADw-/script+AD4-"
    b"+ADw-style+AD4-.h+AHs-display:none+AH0-+ADw-/style+AD4-"
    b"+ADw-span style+AD0AIg-display:none+ACIAPg-SPAN_PAYLOAD+ADw-/span+AD4-"
    b"+ADw-p class+AD0AIg-h+ACIAPg-CLASS_PAYLOAD+ADw-/p+AD4-"
    b"+ADw-p+AD4-Tags" + UNICODE_TAGS.encode("utf-7") + b"+ADw-/p+AD4-"
    b"+ADw-p onclick+AD0AIg-HANDLER_PAYLOAD+ACIAPg-Last.+ADw-/p+AD4-"
)


@pytest.mark.parametrize("encoding", ["7bit", "8bit", "base64"])
@pytest.mark.parametrize("wrapped", [False, True])
def test_utf_7_html_is_cleaned_after_decoding(wrapped: bool, encoding: str, tmp_path: Path) -> None:
    """Tags spelled in UTF-7 do not show in the raw bytes, which hold no ``<script`` or ``display``."""
    body = UTF_7_HTML
    for tag in (b"<script", b"<style", b"<span"):
        assert tag not in body
    # The Unicode Tags are in the message until the conversion removes them.
    assert [hex(ord(char)) for char in body.decode("utf-7") if 0xE0000 <= ord(char) <= 0xE007F] == [
        "0xe0061", "0xe0062", "0xe0063",
    ]
    raw = _eml("text/html; charset=utf-7", _wire(body, encoding), encoding=encoding)
    if wrapped:
        raw = _eml("multipart/alternative; boundary=b", (
            b"--b\r\nContent-Type: text/plain; charset=utf-7\r\n\r\nplain\r\n"
            b"--b\r\nContent-Type: text/html; charset=utf-7\r\nContent-Transfer-Encoding: "
            + encoding.encode() + b"\r\n\r\n" + _wire(body, encoding) + b"\r\n--b--"
        ))

    html_body = parse_eml_bytes(raw, source="a.eml").html_body
    assert html_body is not None and UNICODE_TAGS in html_body

    _front_matter, rendered = _convert(raw, tmp_path)

    assert rendered.startswith("Visible é")
    assert "Tags" in rendered
    assert rendered.endswith("Last.")
    for hidden in ("PAYLOAD", "script", "span", "display", "+AD"):
        assert hidden not in rendered
    assert not any(0xE0000 <= ord(char) <= 0xE007F for char in rendered)


def test_utf_7_markup_under_another_charset_is_text(tmp_path: Path) -> None:
    """No charset is guessed: undeclared UTF-7 stays the ASCII characters that were sent."""
    raw = _eml("text/html; charset=us-ascii", b"<p>+ADw-script+AD4-x</p>")

    assert _convert(raw, tmp_path)[1] == "+ADw-script+AD4-x"


# --- Right labels for double-byte and single-byte charsets ---------------------


@pytest.mark.parametrize("subtype", ["plain", "html"])
@pytest.mark.parametrize("charset, text", [
    ("windows-1252", "“Smart” quotes – 5 €"),
    ("shift_jis", "表示とソースの予定"),  # Trail bytes 0x5C and 0x7C.
    ("gbk", "会议议程和附件"),
    ("gb2312", "会议议程"),
    ("gb18030", "会议议程 𠮷"),
    ("euc-kr", "회의 일정"),
    ("euc-jp", "会議の予定"),
    ("big5", "會議議程許功蓋"),
    ("koi8-r", "Повестка дня"),
    ("windows-1251", "Повестка дня"),
])
def test_declared_legacy_charset_decodes_exactly(charset: str, text: str, subtype: str, tmp_path: Path) -> None:
    data = (f"<p>{text}</p>" if subtype == "html" else text).encode(charset)
    raw = _eml(f"text/{subtype}; charset={charset}", data, encoding="8bit")

    _front_matter, body = _convert(raw, tmp_path)

    assert body == text
    assert "\ufffd" not in body


# --- Wrong labels -------------------------------------------------------------

CP1252 = "“Hi” 5€".encode("windows-1252")


def test_windows_1252_bytes_declared_iso_8859_1_decode_as_declared() -> None:
    """0x80-0x9F are C1 controls in ISO-8859-1. They are kept, not read as another charset."""
    assert {0x80, 0x93, 0x94} <= set(CP1252)

    text = parse_eml_bytes(_eml("text/plain; charset=iso-8859-1", CP1252, encoding="8bit"), source="a.eml").text_body

    assert text.strip() == "\x93Hi\x94 5\x80"
    assert text.strip().encode("iso-8859-1") == CP1252


@pytest.mark.parametrize("parameter", ["; charset=us-ascii", "", "; charset=utf-8", "; charset=no-such-charset"])
def test_windows_1252_bytes_without_a_usable_label_read_as_utf_8(parameter: str) -> None:
    raw = _eml(f"text/plain{parameter}", CP1252, encoding="8bit")

    text = parse_eml_bytes(raw, source="a.eml").text_body

    assert text.strip() == "\ufffdHi\ufffd 5\ufffd"


@pytest.mark.parametrize("subtype", ["plain", "html"])
@pytest.mark.parametrize("charset, good, bad", [
    ("shift_jis", "予定", b"\x81"),
    ("gbk", "议程", b"\xff"),
    ("euc-kr", "일정", b"\xff"),
    ("iso-2022-jp", "予定", b"\xff"),
    ("utf-7", "予定", b"\xff"),
])
def test_invalid_byte_is_replaced_and_the_text_around_it_kept(
    charset: str, good: str, bad: bytes, subtype: str, tmp_path: Path
) -> None:
    data = b"START " + good.encode(charset) + b" " + bad + b" " + good.encode(charset) + b" END"
    if subtype == "html":
        data = b"<p>" + data + b"</p>"
    raw = _eml(f"text/{subtype}; charset={charset}", data, encoding="8bit")

    _front_matter, body = _convert(raw, tmp_path)

    assert body.startswith(f"START {good}")
    assert body.endswith(f"{good} END")
    assert "\ufffd" in body


def test_truncated_iso_2022_jp_keeps_its_text(tmp_path: Path) -> None:
    data = JAPANESE.encode("iso-2022-jp").removesuffix(b"\x1b(B")
    raw = _eml("text/plain; charset=iso-2022-jp", data)

    assert _convert(raw, tmp_path)[1].startswith(JAPANESE)
