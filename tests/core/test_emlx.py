"""Apple Mail ``.emlx``: unwrapping, its metadata, and every path that reads a source file."""

from __future__ import annotations

import builtins
import importlib
import json
import os
import plistlib
import sys
import tracemalloc
from io import BytesIO
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from dead_letter.core import (
    ConvertOptions,
    _pipeline,
    convert,
    convert_bytes,
    convert_dir,
    convert_stream,
    convert_to_bundle,
    iter_convert_dir,
)
from dead_letter.core._emlx import (
    MAX_EMLX_LENGTH_LINE_BYTES,
    MAX_EMLX_PLIST_BYTES,
    EmlxFormatError,
    is_emlx_path,
    is_partial_emlx_path,
    unwrap_emlx,
)
from dead_letter.core._pipeline import convert_to_bundle_with_diagnostics, render_eml_to_markdown
from dead_letter.core.mime import APPLEDOUBLE_MAGIC
from dead_letter.core.types import ParsedEmail

MESSAGE = (
    b"From: Alice <alice@example.com>\nTo: bob@example.com\nSubject: Quarterly plan\n"
    b"Date: Thu, 05 Mar 2026 10:20:00 +0000\n\nHello from Apple Mail.\n"
)
PLIST = b"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
\t<key>conversation-id</key>
\t<integer>4242</integer>
\t<key>date-last-viewed</key>
\t<integer>1772706100</integer>
\t<key>date-received</key>
\t<integer>1772706000</integer>
\t<key>flags</key>
\t<integer>8590195713</integer>
\t<key>original-mailbox</key>
\t<string>imap://alice@mail.example.com/INBOX</string>
\t<key>remote-id</key>
\t<string>91823</string>
\t<key>subject</key>
\t<string>Plist subject</string>
</dict>
</plist>
"""
ALL_FLAGS = (1 << 0) | (1 << 1) | (1 << 2) | (1 << 4) | (1 << 6) | (1 << 8) | (1 << 21)
PARTIAL_ERROR = "delete_partial_emlx_unsupported"
AMBIGUOUS_DELETE_ERROR = "delete_ambiguous_emlx_unsupported"
TAG = "\U000e0041\U000e0042"


def _emlx(message: bytes = MESSAGE, tail: bytes = PLIST) -> bytes:
    return b"%-10d\n" % len(message) + message + tail


def _plist(**values: Any) -> bytes:
    return plistlib.dumps({key.replace("_", "-"): value for key, value in values.items()})


def _write(path: Path, raw: bytes | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_emlx() if raw is None else raw)
    return path


def _codes(raw: bytes, name: str = "1.emlx") -> list[str]:
    result = unwrap_emlx(raw, source_name=name)
    assert all((defect.part_id, defect.severity) == ("emlx", "warning") for defect in result.defects)
    return [defect.code for defect in result.defects]


def _metadata(**values: Any) -> dict[str, Any]:
    result = unwrap_emlx(_emlx(tail=_plist(**values)), source_name="1.emlx")
    assert result.defects == ()
    return result.metadata


def _front_matter(markdown: str | None) -> dict[str, Any]:
    assert markdown is not None
    return yaml.safe_load(markdown.split("---\n")[1])


def _symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks are unavailable")


# Unwrapping ----------------------------------------------------------------------


@pytest.mark.parametrize(("name", "emlx", "partial"), [
    ("1.emlx", True, False),
    ("1.EMLX", True, False),
    ("1.partial.emlx", True, True),
    ("1.Partial.EMLX", True, True),
    ("partial.emlx", True, False),
    ("1.partial.eml", False, False),
    ("1.eml", False, False),
    ("emlx", False, False),
])
def test_names(name: str, emlx: bool, partial: bool) -> None:
    assert (is_emlx_path(Path(name)), is_partial_emlx_path(Path(name))) == (emlx, partial)


def test_realistic_file() -> None:
    result = unwrap_emlx(_emlx(), source_name="1.emlx")
    assert result.message_bytes == MESSAGE
    assert result.defects == ()
    assert result.metadata == {
        "partial": False,
        "flags_raw": 8590195713,
        "flags": ["read"],
        "date_received": "2026-03-05T10:20:00+00:00",
        "remote_id": "91823",
        "original_mailbox": "imap://alice@mail.example.com/INBOX",
    }


def test_flags() -> None:
    assert _metadata(flags=ALL_FLAGS) == {
        "partial": False,
        "flags_raw": ALL_FLAGS,
        "flags": ["read", "deleted", "answered", "flagged", "draft", "forwarded", "junk"],
    }
    assert _metadata(flags=0) == {"partial": False, "flags_raw": 0, "flags": []}
    assert _metadata(flags=1 << 3)["flags"] == []
    assert _metadata(flags=(1 << 63) - 1)["flags_raw"] == (1 << 63) - 1


@pytest.mark.parametrize("value", [True, False, -1, 1 << 63, 1.0, "1", [1]])
def test_other_flags_values_are_ignored(value: Any) -> None:
    assert _metadata(flags=value) == {"partial": False}


@pytest.mark.parametrize(("value", "expected"), [
    (0, "1970-01-01T00:00:00+00:00"),
    (-1, "1969-12-31T23:59:59+00:00"),
    (1.5, "1970-01-01T00:00:01.500000+00:00"),
    (-62135596800, "0001-01-01T00:00:00+00:00"),
    (253402300799, "9999-12-31T23:59:59+00:00"),
    (253402300799.5, "9999-12-31T23:59:59.500000+00:00"),
    (253402300799.875, "9999-12-31T23:59:59.875000+00:00"),
])
def test_date_received(value: float, expected: str) -> None:
    assert _metadata(date_received=value)["date_received"] == expected


@pytest.mark.parametrize("value", [
    b"<true/>", b"<false/>", b"<real>nan</real>", b"<real>inf</real>", b"<real>-inf</real>", b"<real>1e300</real>",
    b"<real>253402300799.9999999</real>",
    b"<integer>253402300800</integer>", b"<integer>-62135596801</integer>", b"<integer>" + b"9" * 400 + b"</integer>",
    b"<string>1772706000</string>", b"<date>2026-03-05T10:20:00Z</date>",
])
def test_other_date_received_values_are_ignored(value: bytes) -> None:
    tail = b"<plist><dict><key>date-received</key>" + value + b"</dict></plist>"
    result = unwrap_emlx(_emlx(tail=tail), source_name="1.emlx")
    assert (result.metadata, result.defects) == ({"partial": False}, ())


def test_strings_are_capped_and_typed() -> None:
    capped = _metadata(remote_id="r" * 600, original_mailbox="m" * 2000)
    assert (len(capped["remote_id"]), len(capped["original_mailbox"])) == (512, 1024)
    assert _metadata(remote_id="", original_mailbox="") == {"partial": False}
    assert _metadata(remote_id=7, original_mailbox=["x"]) == {"partial": False}


@pytest.mark.parametrize("line", [b"%d\n", b"%d\r\n", b"  %d  \n", b"\t%d \t\r\n", b"%d" + b" " * 20 + b"\n", b"000%d\n"])
def test_length_line_forms(line: bytes) -> None:
    result = unwrap_emlx(line % len(MESSAGE) + MESSAGE + PLIST, source_name="1.emlx")
    assert (result.message_bytes, result.defects) == (MESSAGE, ())


@pytest.mark.parametrize("raw", [
    b"", b"\n", b"12", b" \t\n" + MESSAGE, b"0\n" + MESSAGE, b"000\n" + MESSAGE, b"-5\n" + MESSAGE, b"+5\n" + MESSAGE,
    b"1_0\n" + MESSAGE, b"1 0\n" + MESSAGE, b"0x10\n" + MESSAGE, b"1.0\n" + MESSAGE, b"1e1\n" + MESSAGE,
    "\u0661\u0662\n".encode() + MESSAGE, b"\xb2\n" + MESSAGE, b"\xef\xbb\xbf10\n" + MESSAGE, MESSAGE,
    b"5".rjust(MAX_EMLX_LENGTH_LINE_BYTES) + b"\n" + MESSAGE, b"9" * 5000 + b"\n" + MESSAGE,
])
def test_invalid_length(raw: bytes) -> None:
    with pytest.raises(EmlxFormatError) as caught:
        unwrap_emlx(raw, source_name="1.emlx")
    assert caught.value.code == "emlx_invalid_length"


def test_longest_length_line() -> None:
    line = b"5".rjust(MAX_EMLX_LENGTH_LINE_BYTES - 1) + b"\n"
    assert unwrap_emlx(line + b"A: b\n", source_name="1.emlx").message_bytes == b"A: b\n"


def test_truncated() -> None:
    for raw in (b"10\n123456789", b"1\n", b"9" * 31 + b"\n" + MESSAGE):
        with pytest.raises(EmlxFormatError) as caught:
            unwrap_emlx(raw, source_name="1.emlx")
        assert caught.value.code == "emlx_truncated"
        assert "9" not in str(caught.value)
    assert unwrap_emlx(b"10\n1234567890", source_name="1.emlx").message_bytes == b"1234567890"


def test_partial_name_is_reported() -> None:
    result = unwrap_emlx(_emlx(), source_name="1.PARTIAL.emlx")
    assert result.metadata["partial"] is True
    assert result.metadata["remote_id"] == "91823"
    assert _codes(_emlx(), "1.partial.emlx") == ["emlx_partial_content_missing"]
    assert _codes(_emlx(tail=b""), "1.partial.emlx") == ["emlx_partial_content_missing", "emlx_metadata_unreadable"]


@pytest.mark.parametrize("tail", [
    b"\xef\xbb\xbf" + PLIST, b"\r\n \t\xef\xbb\xbf\n" + PLIST, PLIST.split(b"\n", 2)[2], PLIST.rstrip() + b" \r\n\t",
])
def test_accepted_plist_surroundings(tail: bytes) -> None:
    result = unwrap_emlx(_emlx(tail=tail), source_name="1.emlx")
    assert (result.defects, result.metadata["remote_id"]) == ((), "91823")


BILLION_LAUGHS = (
    b'<?xml version="1.0"?><!DOCTYPE plist [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">]>'
    b"<plist><dict><key>remote-id</key><string>&b;</string></dict></plist>"
)
XXE = (
    b'<?xml version="1.0"?><!DOCTYPE plist [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
    b"<plist><dict><key>remote-id</key><string>&x;</string></dict></plist>"
)


@pytest.mark.parametrize("tail", [
    b"", b" \r\n\t", b"\xef\xbb\xbf", b"<plist><dict><key>flags</key></plist>", PLIST[:-20], b"<plist/>",
    b"<plist><array><integer>1</integer></array></plist>", b"<plist><string>x</string></plist>",
    b"<plist><dict><key>flags</key><integer>x</integer></dict></plist>", BILLION_LAUGHS, XXE,
    b"<plist>" + b"<array>" * 50_000 + b"</plist>",
])
def test_unreadable_plist_is_only_a_warning(tail: bytes) -> None:
    result = unwrap_emlx(_emlx(tail=tail), source_name="1.emlx")
    assert (result.message_bytes, result.metadata) == (MESSAGE, {"partial": False})
    assert [defect.code for defect in result.defects] == ["emlx_metadata_unreadable"]


def test_binary_plist_is_never_parsed() -> None:
    binary = plistlib.dumps({"remote-id": "x"}, fmt=plistlib.FMT_BINARY)
    assert _codes(_emlx(tail=binary)) == ["emlx_trailing_bytes", "emlx_metadata_unreadable"]


def test_oversized_plist_is_not_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    def document(size: int) -> bytes:
        head, end = b"<plist><dict><key>remote-id</key><string>x</string>", b"</dict></plist>"
        return head + b" " * (size - len(head) - len(end)) + end

    assert _codes(_emlx(tail=document(MAX_EMLX_PLIST_BYTES))) == []
    monkeypatch.setattr(plistlib, "loads", lambda *_args, **_kwargs: pytest.fail("parsed an oversized plist"))
    assert _codes(_emlx(tail=document(MAX_EMLX_PLIST_BYTES + 1))) == ["emlx_metadata_unreadable"]
    assert _codes(_emlx(tail=b"<plist>" + b" " * MAX_EMLX_PLIST_BYTES)) == ["emlx_metadata_unreadable"]


@pytest.mark.parametrize("error", [RecursionError, OverflowError, MemoryError, KeyError])
def test_any_plist_parser_error_is_a_warning(monkeypatch: pytest.MonkeyPatch, error: type[Exception]) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise error("SECRET")

    monkeypatch.setattr(plistlib, "loads", broken)
    result = unwrap_emlx(_emlx(), source_name="1.emlx")
    assert [defect.code for defect in result.defects] == ["emlx_metadata_unreadable"]
    assert "SECRET" not in result.defects[0].message


@pytest.mark.parametrize("tail", [b"SMUGGLED\n" + PLIST, PLIST + b"SMUGGLED", b"SMUGGLED" + PLIST + b"SMUGGLED", PLIST * 2])
def test_bytes_around_the_plist_are_reported_once(tail: bytes) -> None:
    result = unwrap_emlx(_emlx(tail=tail), source_name="1.emlx")
    assert [defect.code for defect in result.defects] == ["emlx_trailing_bytes"]
    assert result.message_bytes == MESSAGE
    assert result.metadata["remote_id"] == "91823"
    assert "SMUGGLED" not in repr((result.metadata, result.defects))


def test_trailing_bytes_without_a_plist() -> None:
    assert _codes(_emlx(tail=b"rest of the message")) == ["emlx_trailing_bytes", "emlx_metadata_unreadable"]


def test_xml_prolog_comments_pis_and_close_tag_whitespace() -> None:
    body = b"<dict><key>flags</key><integer>1</integer></dict>"
    plist = b"<plist>" + body + b"</plist>"
    for clean_tail in (
        b'<?xml version="1.0"?><!-- </plist> -->' + plist,
        b"<!-- leading comment -->" + plist,
        b"<?processing instruction?>" + plist,
        plist + b"<!-- trailing comment -->",
        # Trailing comment crossing the 16 KiB expat chunk boundary.
        b"<plist>" + b" " * 16_300 + body + b"</plist><!-- " + b"x" * 200 + b" -->",
    ):
        result = unwrap_emlx(_emlx(tail=clean_tail), source_name="1.emlx")
        assert result.defects == ()
        assert result.metadata["flags_raw"] == 1
        assert not result.framing_unsafe_to_delete

    spaced_close = unwrap_emlx(_emlx(tail=plist[:-1] + b" >LOST"), source_name="1.emlx")
    assert [d.code for d in spaced_close.defects] == ["emlx_trailing_bytes"]
    assert spaced_close.metadata["flags_raw"] == 1
    assert spaced_close.framing_unsafe_to_delete


@pytest.mark.parametrize("tail", [
    b'<!DOCTYPE plist [<!ENTITY a "x">]><plist><dict><key>flags</key><integer>1</integer></dict></plist>',
    b'<!DOCTYPE plist [<!ENTITY % pe "x">]><plist><dict><key>flags</key><integer>1</integer></dict></plist>',
    b'<!DOCTYPE plist [%missing;<!ENTITY x "a">]><plist><dict><key>flags</key><integer>1</integer></dict></plist>',
    b'<!DOCTYPE plist [<!ENTITY amp "&#38;#38;">]><plist><dict><key>flags</key><integer>1</integer></dict></plist>',
])
def test_declaration_free_doctype_entity_is_refused(tail: bytes) -> None:
    result = unwrap_emlx(_emlx(tail=tail), source_name="1.emlx")
    assert [d.code for d in result.defects] == ["emlx_metadata_unreadable"]
    assert result.metadata == {"partial": False}
    assert result.framing_unsafe_to_delete


def test_plist_cap_boundary_with_trailing_misc_and_junk() -> None:
    base = b"<plist><dict><key>flags</key><integer>1</integer></dict></plist>"

    def padded(size: int) -> bytes:
        return base.replace(b"<dict>", b" " * (size - len(base)) + b"<dict>")

    # Exact cap plus whitespace is accepted; exact cap plus comment/PI exceeds cap and refuses deletion.
    cap_ws = unwrap_emlx(_emlx(tail=padded(MAX_EMLX_PLIST_BYTES) + b" \r\n\t"), source_name="1.emlx")
    assert cap_ws.defects == () and cap_ws.metadata["flags_raw"] == 1 and not cap_ws.framing_unsafe_to_delete

    cap_fit_comment = unwrap_emlx(
        _emlx(tail=padded(MAX_EMLX_PLIST_BYTES - 10) + b"<!--abc-->"), source_name="1.emlx",
    )
    assert (
        cap_fit_comment.defects == ()
        and cap_fit_comment.metadata["flags_raw"] == 1
        and not cap_fit_comment.framing_unsafe_to_delete
    )

    for over_tail in (
        padded(MAX_EMLX_PLIST_BYTES) + b"<!--abc-->",
        padded(MAX_EMLX_PLIST_BYTES) + b"<!--" + b"x" * 100 + b"-->",
        padded(MAX_EMLX_PLIST_BYTES - 1) + b"<!--abc-->",
        padded(MAX_EMLX_PLIST_BYTES) + b"<?pi?>",
    ):
        over = unwrap_emlx(_emlx(tail=over_tail), source_name="1.emlx")
        assert over.metadata == {"partial": False}
        assert "emlx_metadata_unreadable" in [d.code for d in over.defects]
        assert over.framing_unsafe_to_delete

    cap_junk = unwrap_emlx(_emlx(tail=padded(MAX_EMLX_PLIST_BYTES) + b"LOST"), source_name="1.emlx")
    assert [d.code for d in cap_junk.defects] == ["emlx_trailing_bytes"]
    assert cap_junk.metadata["flags_raw"] == 1 and cap_junk.framing_unsafe_to_delete


def test_junk_prefixed_comments_and_immediate_closing_tag_junk() -> None:
    p1 = b"<plist><dict><key>flags</key><integer>1</integer></dict></plist>"
    p2 = b"<plist><dict><key>flags</key><integer>2</integer></dict></plist>"

    # Commented-out plist inside leading junk must not shadow the real plist.
    commented = unwrap_emlx(_emlx(tail=b"JUNK<!--" + p1 + b"-->" + p2), source_name="1.emlx")
    assert [d.code for d in commented.defects] == ["emlx_trailing_bytes"]
    assert commented.metadata["flags_raw"] == 2 and commented.framing_unsafe_to_delete

    # Commented-out plist with no real plist yields no false metadata.
    only_commented = unwrap_emlx(_emlx(tail=b"JUNK<!--" + p1 + b"-->"), source_name="1.emlx")
    assert [d.code for d in only_commented.defects] == ["emlx_trailing_bytes", "emlx_metadata_unreadable"]
    assert only_commented.metadata == {"partial": False} and only_commented.framing_unsafe_to_delete

    # Immediate stray closing tag after </plist> preserves valid metadata and reports trailing bytes.
    for stray in (p1 + b"</wrapper>", p1 + b"  </wrapper>", p1 + b"<!-- broken"):
        res = unwrap_emlx(_emlx(tail=stray), source_name="1.emlx")
        assert [d.code for d in res.defects] == ["emlx_trailing_bytes"]
        assert res.metadata["flags_raw"] == 1 and res.framing_unsafe_to_delete

    self_closing = unwrap_emlx(_emlx(tail=b'<plist version="1>0"/></plist>'), source_name="1.emlx")
    assert [d.code for d in self_closing.defects] == ["emlx_trailing_bytes", "emlx_metadata_unreadable"]
    assert self_closing.metadata == {"partial": False} and self_closing.framing_unsafe_to_delete


def test_junk_before_declaration_free_entity_cannot_bypass_refusal() -> None:
    tail = b'JUNK<!DOCTYPE plist [<!ENTITY a "x">]><plist><dict><key>flags</key><integer>1</integer></dict></plist>'
    result = unwrap_emlx(_emlx(tail=tail), source_name="1.emlx")
    assert [d.code for d in result.defects] == ["emlx_trailing_bytes", "emlx_metadata_unreadable"]
    assert result.metadata == {"partial": False}
    assert result.framing_unsafe_to_delete


@pytest.mark.parametrize(("tail", "expected_codes", "unsafe_delete"), [
    (
        b"<plistX><dict><key>flags</key><integer>1</integer></dict></plistX>",
        ["emlx_trailing_bytes", "emlx_metadata_unreadable"],
        True,
    ),
    (
        b'<?xml version="1.0"?><dict><key>flags</key><integer>1</integer></dict>',
        ["emlx_metadata_unreadable"],
        True,
    ),
    (
        b"<plist><dict><key>flags</key><integer>1</integer></dict>"
        b"<dict><key>flags</key><integer>2</integer></dict></plist>",
        ["emlx_metadata_unreadable"],
        False,
    ),
])
def test_malformed_plist_root_and_multiple_children_rejected(
    tail: bytes, expected_codes: list[str], unsafe_delete: bool,
) -> None:
    result = unwrap_emlx(_emlx(tail=tail), source_name="1.emlx")
    assert [d.code for d in result.defects] == expected_codes
    assert result.metadata == {"partial": False}
    assert result.framing_unsafe_to_delete is unsafe_delete


def test_oversized_plist_framing_does_not_copy_large_tail() -> None:
    payload = _emlx(tail=b"JUNK<plist>" + b" " * (4 * 1024 * 1024) + b"</plist>!")
    tracemalloc.start()
    try:
        result = unwrap_emlx(payload, source_name="1.emlx")
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert [d.code for d in result.defects] == ["emlx_trailing_bytes", "emlx_metadata_unreadable"]
    assert result.framing_unsafe_to_delete
    assert peak < 512 * 1024


def test_source_metadata_nested_flags_isolated_across_snapshots(root: Path) -> None:
    source = _write(root / "1.emlx")
    parsed = _pipeline._parse_source_bytes(
        source.read_bytes(), source=source, options=ConvertOptions(), include_attachment_payloads=False,
    )
    _result, cleaned, rendered, _diagnostics = _pipeline._build_rendered_markdown(
        source, ConvertOptions(), parsed=parsed,
    )
    assert parsed.source_metadata is not None and cleaned.source_metadata is not None
    rendered_flags = rendered.front_matter["source_emlx"]["flags"]
    assert rendered_flags is not parsed.source_metadata["source_emlx"]["flags"]
    assert rendered_flags is not cleaned.source_metadata["source_emlx"]["flags"]
    rendered_flags.append("mutated")
    assert "mutated" not in parsed.source_metadata["source_emlx"]["flags"]
    assert "mutated" not in cleaned.source_metadata["source_emlx"]["flags"]


# Conversion ----------------------------------------------------------------------


@pytest.fixture
def root(tmp_path: Path) -> Path:
    directory = tmp_path.resolve() / "mail"
    directory.mkdir()
    return directory


def test_convert(root: Path) -> None:
    source = _write(root / "1.emlx")
    before = source.read_bytes()
    result = convert(source)
    assert (result.success, result.subject, result.output) == (True, "Quarterly plan", root / "quarterly-plan.md")
    assert result.output is not None
    markdown = result.output.read_text(encoding="utf-8")
    assert source.read_bytes() == before
    assert _front_matter(markdown) == {
        "source": "1.emlx",
        "subject": "Quarterly plan",
        "sender": "alice@example.com",
        "date": "2026-03-05T10:20:00+00:00",
        "attachments": [],
        "source_emlx": unwrap_emlx(before, source_name="1.emlx").metadata,
    }
    assert markdown.endswith("\n\nHello from Apple Mail.\n")


def test_all_paths_give_the_same_markdown(root: Path, tmp_path: Path) -> None:
    source = _write(root / "1.emlx")
    rendered, markdown = render_eml_to_markdown(source)
    assert rendered.success and markdown is not None
    outputs = [
        convert(source, output=tmp_path / "convert").output,
        convert_dir(root, output=tmp_path / "dir")[0].output,
        next(iter(iter_convert_dir(root, output=tmp_path / "iter"))).output,
        convert_to_bundle(source, bundle_root=tmp_path / "bundle", source_handling="copy").markdown,
    ]
    for output in outputs:
        assert output is not None
        assert output.read_text(encoding="utf-8") == markdown
    _result, _parsed, snapshot, _diagnostics = _pipeline._build_rendered_markdown(source, ConvertOptions())
    assert _pipeline.serialize_markdown(snapshot) == markdown


def test_body_matches_the_same_message_as_eml(root: Path) -> None:
    _result, emlx = render_eml_to_markdown(_write(root / "1.emlx"))
    _result, eml = render_eml_to_markdown(_write(root / "1.eml", MESSAGE))
    with_metadata, plain = _front_matter(emlx), _front_matter(eml)
    assert with_metadata.pop("source_emlx") and with_metadata.pop("source") == "1.emlx"
    assert plain.pop("source") == "1.eml"
    assert with_metadata == plain


def test_uppercase_suffix_and_symlink_targets(root: Path) -> None:
    source = _write(root / "1.EMLX")
    assert convert(source, options=ConvertOptions(dry_run=True)).success
    _symlink(root / "alias.eml", source)
    _result, markdown = render_eml_to_markdown(root / "alias.eml")
    assert _front_matter(markdown)["source"] == "1.EMLX"


def test_name_without_a_subject(root: Path) -> None:
    source = _write(root / "12345.partial.emlx", _emlx(b"From: a@example.com\n\nBody\n"))
    assert convert(source).output == root / "12345-partial.md"


def test_plist_keys_never_shadow_the_message(root: Path) -> None:
    hostile = plistlib.dumps({
        key: "EVIL" for key in (
            "subject", "sender", "from", "to", "date", "source", "attachments", "headers", "source_emlx", "partial",
            "flags_raw", "remote_id",
        )
    })
    _result, markdown = render_eml_to_markdown(
        _write(root / "1.emlx", _emlx(tail=hostile)), options=ConvertOptions(include_all_headers=True),
    )
    assert markdown is not None and "EVIL" not in markdown
    assert _front_matter(markdown)["source_emlx"] == {"partial": False}


def test_source_metadata_never_replaces_a_standard_field(root: Path) -> None:
    parsed = ParsedEmail(
        source=root / "1.emlx", subject="S", sender="A", date=None, text_body="", html_body=None, headers={},
        attachments=[], source_metadata={"subject": "EVIL", "source": "EVIL", "source_emlx": {"partial": False}},
    )
    front_matter = _pipeline.render_markdown(parsed, _pipeline.ThreadedContent(zones=[])).front_matter
    assert (front_matter["subject"], front_matter["source"]) == ("S", "1.emlx")
    assert front_matter["source_emlx"] == {"partial": False}


def test_hidden_characters_in_the_metadata(root: Path, tmp_path: Path) -> None:
    tail = _plist(remote_id=f"id{TAG}", original_mailbox=f"INBOX{TAG}")
    source = _write(root / "1.emlx", _emlx(tail=tail))

    def run(**options: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        result, diagnostics = convert_to_bundle_with_diagnostics(
            source, bundle_root=tmp_path / "out", options=ConvertOptions(**options), source_handling="copy",
        )
        assert result.markdown is not None and diagnostics is not None
        return _front_matter(result.markdown.read_text(encoding="utf-8"))["source_emlx"], diagnostics

    metadata, diagnostics = run()
    assert metadata == {"partial": False, "remote_id": "id", "original_mailbox": "INBOX"}
    assert diagnostics["stripped_hidden_text"] == {"count": 2, "reasons": ["unicode_tag_smuggling"]}
    metadata, diagnostics = run(strip_hidden_text=False)
    assert (metadata["remote_id"], metadata["original_mailbox"]) == (f"id{TAG}", f"INBOX{TAG}")
    assert "stripped_hidden_text" not in diagnostics


def test_metadata_cleaning_makes_new_dicts(root: Path) -> None:
    source = _write(root / "1.emlx", _emlx(tail=_plist(remote_id=TAG, original_mailbox=f"INBOX{TAG}")))
    parsed = _pipeline._parse_source_bytes(
        source.read_bytes(), source=source, options=ConvertOptions(), include_attachment_payloads=False,
    )
    original = json.dumps(parsed.source_metadata)
    _result, cleaned, _rendered, _diagnostics = _pipeline._build_rendered_markdown(
        source, ConvertOptions(), parsed=parsed,
    )
    # A value made only of hidden characters is dropped, as an empty one is.
    assert cleaned.source_metadata == {"source_emlx": {"partial": False, "original_mailbox": "INBOX"}}
    assert json.dumps(parsed.source_metadata) == original


def test_line_breaks_in_the_metadata_stay_inside_one_yaml_value(root: Path) -> None:
    value = "INBOX\n---\nsubject: EVIL"
    _result, markdown = render_eml_to_markdown(
        _write(root / "1.emlx", _emlx(tail=_plist(original_mailbox=value))),
    )
    assert markdown is not None and "\nsubject: EVIL" not in markdown
    loaded = yaml.safe_load(markdown.split("\n---\n\n")[0])
    assert (loaded["subject"], loaded["source_emlx"]["original_mailbox"]) == ("Quarterly plan", value)


@pytest.mark.parametrize(("raw", "code"), [(MESSAGE, "emlx_invalid_length"), (b"99999\n" + MESSAGE, "emlx_truncated")])
def test_format_errors_are_failed_results(root: Path, tmp_path: Path, raw: bytes, code: str) -> None:
    source = _write(root / "1.emlx", raw)
    _write(root / "2.emlx")
    out = tmp_path / "out"
    delete = ConvertOptions(delete_eml=True)
    bundle, diagnostics = convert_to_bundle_with_diagnostics(source, bundle_root=out, source_handling="delete")
    rendered, markdown = render_eml_to_markdown(source)
    assert (bundle.bundle, diagnostics, markdown) == (None, None, None)
    for result in (bundle, rendered, convert(source, output=out, options=delete)):
        assert (result.success, result.error_code) == (False, code)
    assert not out.exists() or list(out.iterdir()) == []
    for results in (convert_dir(root, output=out), list(iter_convert_dir(root, output=out, options=delete))):
        assert [(item.success, item.error_code) for item in results] == [(False, code), (True, None)]
    assert source.read_bytes() == raw


def test_warnings_degrade_the_state(root: Path, tmp_path: Path) -> None:
    source = _write(root / "1.emlx", _emlx(tail=b"SMUGGLED"))
    result, diagnostics = convert_to_bundle_with_diagnostics(source, bundle_root=tmp_path, source_handling="copy")
    assert result.success and diagnostics is not None
    assert diagnostics["state"] == "degraded"
    assert [item["code"] for item in diagnostics["warnings"]] == ["emlx_trailing_bytes", "emlx_metadata_unreadable"]
    assert result.markdown is not None and "SMUGGLED" not in result.markdown.read_text(encoding="utf-8")


def test_partial_never_reads_the_attachments_directory(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _write(root / "Messages" / "1.partial.emlx")
    attachments = root / "Attachments" / "1" / "2"
    _write(attachments / "secret.txt", b"SECRET")
    _write(root / "Messages" / "Attachments" / "1" / "2" / "secret.txt", b"SECRET")
    _symlink(attachments / "link.txt", _write(tmp_path / "outside.txt", b"SECRET"))
    touched: list[str] = []

    def spy(owner: Any, name: str) -> None:
        original = getattr(owner, name)

        def wrapped(path: Any, *args: Any, **kwargs: Any) -> Any:
            touched.append(os.fspath(path) if isinstance(path, (str, os.PathLike)) else "")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(owner, name, wrapped)

    for owner, name in ((builtins, "open"), (os, "open"), (os, "scandir"), (os, "listdir")):
        spy(owner, name)
    result, diagnostics = convert_to_bundle_with_diagnostics(
        source, bundle_root=tmp_path / "out", source_handling="copy",
    )
    monkeypatch.undo()

    assert any(path.endswith("1.partial.emlx") for path in touched)
    assert not any("Attachments" in path for path in touched)
    assert result.success and result.attachments == [] and result.markdown is not None and diagnostics is not None
    markdown = result.markdown.read_text(encoding="utf-8")
    assert "SECRET" not in markdown and _front_matter(markdown)["source_emlx"]["partial"] is True
    assert diagnostics["state"] == "degraded"
    assert [item["code"] for item in diagnostics["warnings"]] == ["emlx_partial_content_missing"]


# Source handling -----------------------------------------------------------------


@pytest.mark.parametrize("handling", ["copy", "move", "delete"])
def test_bundle_of_a_complete_file(root: Path, tmp_path: Path, handling: Any) -> None:
    source = _write(root / "1.emlx")
    raw = source.read_bytes()
    result = convert_to_bundle(source, bundle_root=tmp_path / "out", source_handling=handling)
    assert result.success and result.bundle == (tmp_path / "out" / "1").resolve()
    assert source.exists() is (handling == "copy")
    if handling == "delete":
        assert result.source_artifact is None
    else:
        assert result.source_artifact == result.bundle / "1.emlx"
        assert result.source_artifact.read_bytes() == raw


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("handling", ["move", "delete"])
def test_bundle_refuses_to_remove_a_partial_file(root: Path, tmp_path: Path, handling: Any, dry_run: bool) -> None:
    source = _write(root / "1.partial.emlx")
    with pytest.raises(ValueError, match=PARTIAL_ERROR):
        convert_to_bundle(
            source, bundle_root=tmp_path / "out", source_handling=handling, options=ConvertOptions(dry_run=dry_run),
        )
    assert source.exists() and not (tmp_path / "out").exists()


def test_bundle_default_move_refuses_a_partial_file(root: Path, tmp_path: Path) -> None:
    source = _write(root / "1.partial.emlx")
    with pytest.raises(ValueError, match=PARTIAL_ERROR):
        convert_to_bundle(source, bundle_root=tmp_path / "out")
    _symlink(root / "alias.emlx", source)
    with pytest.raises(ValueError, match=PARTIAL_ERROR):
        convert_to_bundle(root / "alias.emlx", bundle_root=tmp_path / "out")
    copied = convert_to_bundle(source, bundle_root=tmp_path / "out", source_handling="copy")
    assert copied.source_artifact is not None and copied.source_artifact.read_bytes() == source.read_bytes()
    assert source.exists()


def test_delete_eml(root: Path, tmp_path: Path) -> None:
    out, delete = tmp_path / "out", ConvertOptions(delete_eml=True)
    complete, partial = _write(root / "1.emlx"), _write(root / "2.partial.emlx")
    assert convert(complete, output=out, options=delete).success
    assert not complete.exists()
    written = sorted(out.iterdir())

    _symlink(root / "alias.emlx", partial)
    for path in (partial, root / "alias.emlx"):
        result = convert(path, output=out, options=delete)
        assert (result.success, result.output, result.error_code) == (False, None, PARTIAL_ERROR)
        assert (result.error or "").startswith(PARTIAL_ERROR)
    assert partial.exists() and sorted(out.iterdir()) == written
    # A dry run deletes nothing, so there is nothing to refuse.
    assert convert(partial, options=ConvertOptions(delete_eml=True, dry_run=True)).success
    assert partial.exists()


def test_changed_emlx_is_not_deleted(root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = _write(root / "1.emlx")
    original = _pipeline._run_pipeline

    def change(*args: Any, **kwargs: Any) -> Any:
        source.write_bytes(_emlx(MESSAGE + b"newer\n"))
        return original(*args, **kwargs)

    monkeypatch.setattr(_pipeline, "_run_pipeline", change)
    assert not convert(source, output=tmp_path / "out", options=ConvertOptions(delete_eml=True)).success
    assert b"newer" in source.read_bytes()


@pytest.mark.parametrize("run", [convert_dir, iter_convert_dir])
def test_directory_delete_keeps_only_partial_files(root: Path, tmp_path: Path, run: Any) -> None:
    _write(root / "1.eml", MESSAGE)
    _write(root / "2.emlx")
    partial = _write(root / "3.partial.emlx")
    _write(root / "4.emlx")
    results = list(run(root, output=tmp_path / "out", options=ConvertOptions(delete_eml=True)))
    assert [(item.success, item.error_code) for item in results] == [
        (True, None), (True, None), (False, PARTIAL_ERROR), (True, None),
    ]
    assert list(root.iterdir()) == [partial]


def test_short_byte_count_refuses_destructive_deletion_but_allows_bundle_move(root: Path, tmp_path: Path) -> None:
    ambiguous_raw = b"17\nSubject: Test\n\nOKLOST" + PLIST
    bad = _write(root / "bad.emlx", ambiguous_raw)
    good = _write(root / "good.emlx")
    out = tmp_path / "out"
    delete = ConvertOptions(delete_eml=True)

    # Single-file convert and convert_with_markdown refuse without creating output or deleting.
    res, md = _pipeline.convert_with_markdown(bad, output=out, options=delete)
    assert (res.success, res.output, res.error_code, md) == (False, None, AMBIGUOUS_DELETE_ERROR, None)
    assert bad.read_bytes() == ambiguous_raw and not out.exists()

    # Dry-run disables deletion, so non-destructive preview still succeeds.
    assert convert(bad, output=out, options=ConvertOptions(delete_eml=True, dry_run=True)).success
    assert bad.read_bytes() == ambiguous_raw and not out.exists()

    # Bundle source_handling="delete" refuses (even in dry-run) before creating a bundle.
    for dry_run in (False, True):
        bundle, diag = convert_to_bundle_with_diagnostics(
            bad, bundle_root=tmp_path / "bundles", source_handling="delete", options=ConvertOptions(dry_run=dry_run),
        )
        assert (bundle.success, bundle.bundle, bundle.error_code, diag) == (False, None, AMBIGUOUS_DELETE_ERROR, None)
    assert bad.read_bytes() == ambiguous_raw and not (tmp_path / "bundles").exists()

    # Directory convert_dir and iter_convert_dir refuse only the ambiguous file; clean files succeed.
    for run in (convert_dir, iter_convert_dir):
        sub_root = tmp_path / f"dir-{run.__name__}"
        sub_bad = _write(sub_root / "a.emlx", ambiguous_raw)
        _write(sub_root / "b.emlx")
        sub_out = tmp_path / f"out-{run.__name__}"
        results = list(run(sub_root, output=sub_out, options=delete))
        assert [(r.success, r.error_code) for r in results] == [(False, AMBIGUOUS_DELETE_ERROR), (True, None)]
        assert [p.name for p in sub_root.iterdir()] == ["a.emlx"] and sub_bad.read_bytes() == ambiguous_raw

    # Bundle move retains the original bytes verbatim, so it stays permitted.
    moved = convert_to_bundle(bad, bundle_root=tmp_path / "moved", source_handling="move")
    assert moved.success and moved.source_artifact is not None
    assert moved.source_artifact.read_bytes() == ambiguous_raw and not bad.exists()
    assert good.exists()


def test_convert_dir_refuses_entry_repointed_outside_after_discovery(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    victim = _write(root / "a.partial.emlx")
    outside = _write(tmp_path / "outside" / "secret.emlx")
    before_outside = outside.read_bytes()
    real_snapshot = _pipeline._snapshot_eml_files

    def swap_after_snapshot(source_dir: Path, **kwargs: Any) -> list[tuple[Path, Path, tuple[int, int]]]:
        entries = real_snapshot(source_dir, **kwargs)
        victim.unlink()
        _symlink(victim, outside)
        return entries

    monkeypatch.setattr(_pipeline, "_snapshot_eml_files", swap_after_snapshot)
    out = tmp_path / "out"
    (result,) = convert_dir(root, output=out, options=ConvertOptions(delete_eml=True))
    assert (result.success, result.output) == (False, None)
    assert outside.read_bytes() == before_outside
    assert not out.exists()


def test_zero_inode_admission_pins_original_resolved_path_across_second_resolution(
    root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = _write(root / "a.emlx")
    second = _write(root / "b.emlx")
    opened: list[Path] = []
    real_open = _pipeline._open_regular_file

    def spy_open(path: str | Path, **kwargs: Any) -> Any:
        opened.append(Path(path))
        return real_open(path, **kwargs)

    real_resolve = Path.resolve
    first_resolves = 0

    def swap_on_second_resolve(self: Path, strict: bool = False) -> Path:
        nonlocal first_resolves
        if self == first:
            first_resolves += 1
            return first if first_resolves == 1 else second
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(_pipeline, "_open_regular_file", spy_open)
    with patch.object(Path, "resolve", swap_on_second_resolve):
        (result,) = list(_pipeline._iter_admitted_files(root, [(first, first, (1, 0))], None, ConvertOptions()))
    assert (result.success, result.output) == (False, None)
    assert opened == []


def test_appledouble_probe_skips_alias_targeting_disallowed_suffix(
    root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = _write(root / "target.emlx")
    _symlink(root / "._alias.eml", target)
    probed: list[Path] = []
    monkeypatch.setattr(_pipeline, "is_appledouble_sidecar", lambda path: probed.append(path) or False)
    retained = _pipeline._snapshot_eml_files(root)
    assert probed == []
    assert [listed.name for listed, _resolved, _id in retained] == ["._alias.eml"]


# Directories ---------------------------------------------------------------------


@pytest.mark.parametrize("run", [convert_dir, iter_convert_dir])
def test_directory_admission(root: Path, tmp_path: Path, run: Any) -> None:
    _write(root / "a.eml", MESSAGE)
    _write(root / "b.emlx")
    _write(root / "sub" / "c.EMLX")
    _write(root / "d.partial.emlx")
    _write(root / "._b.emlx", APPLEDOUBLE_MAGIC + b"\x00" * 40)
    _write(root / "note.txt", b"SECRET")
    outside = _write(tmp_path / "outside" / "x.emlx", _emlx(b"Subject: SECRET\n\nSECRET\n"))
    _symlink(root / "escape.emlx", outside)
    _symlink(root / "alias.emlx", root / "b.emlx")
    _symlink(root / "text.emlx", root / "note.txt")

    results = list(run(root, output=tmp_path / "out"))
    assert [(item.source.relative_to(root).as_posix(), item.success) for item in results] == [
        ("a.eml", True), ("b.emlx", True), ("d.partial.emlx", True), ("sub/c.EMLX", True), ("text.emlx", False),
    ]
    assert "Expected a .eml, .emlx or .msg file" in (results[-1].error or "")
    assert (tmp_path / "out" / "sub" / "quarterly-plan.md").exists()
    assert not any("SECRET" in path.read_text(encoding="utf-8") for path in (tmp_path / "out").rglob("*.md"))


def test_internal_listings_default_to_eml(root: Path) -> None:
    eml = _write(root / "a.eml", MESSAGE)
    _write(root / "b.emlx")
    assert list(_pipeline._scan_eml_paths(root).values()) == [eml]
    assert _pipeline._iter_source_eml_files(root) == [eml]
    assert [listed for listed, _resolved, _identity in _pipeline._snapshot_eml_files(root)] == [eml]
    assert list(_pipeline._admit_source_eml_files(root, limit=10)) == [eml]


# What stays RFC 5322 only --------------------------------------------------------


@pytest.mark.parametrize("name", ["message.eml", "1.emlx", "1.partial.emlx"])
def test_in_memory_conversion_never_unwraps(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_pipeline, "unwrap_emlx", lambda *_args, **_kwargs: pytest.fail("unwrapped in-memory input"))
    for output in (convert_bytes(_emlx(), source_name=name), convert_stream(BytesIO(_emlx()), source_name=name)):
        assert output.metadata["subject"] != "Quarterly plan"
        assert output.markdown is None or "source_emlx" not in output.markdown


def test_mcp_ignores_emlx(root: Path, tmp_path: Path) -> None:
    mcp_server = pytest.importorskip("dead_letter.backend.mcp_server")
    source = _write(root / "b.emlx")
    _write(root / "a.eml", MESSAGE)
    summary = json.loads(mcp_server.convert_directory(str(root), output_directory=str(tmp_path / "out")))
    assert (summary["total"], summary["successes"], summary["errors"]) == (1, 1, [])
    for call in (
        lambda: mcp_server.convert_eml(str(source)),
        lambda: mcp_server.convert_eml_to_bundle(str(source), bundle_root=str(tmp_path / "bundles")),
        lambda: mcp_server.get_diagnostics(str(source)),
    ):
        with pytest.raises(mcp_server.ToolError, match="Expected a .eml file"):
            call()


def test_mcp_does_not_follow_an_eml_symlink_to_emlx(root: Path, tmp_path: Path) -> None:
    mcp_server = pytest.importorskip("dead_letter.backend.mcp_server")
    _write(root / "b.emlx")
    _symlink(root / "a.eml", root / "b.emlx")
    summary = json.loads(mcp_server.convert_directory(str(root), output_directory=str(tmp_path / "out")))
    assert (summary["total"], summary["successes"], len(summary["errors"])) == (1, 0, 1)
    assert not (tmp_path / "out").exists()


def test_mcp_single_file_rejects_symlink_swap_to_emlx(root: Path, tmp_path: Path) -> None:
    mcp_server = pytest.importorskip("dead_letter.backend.mcp_server")
    eml = _write(root / "a.eml", MESSAGE)
    emlx = _write(root / "b.emlx")
    link = root / "link.eml"
    _symlink(link, eml)

    for call in (
        lambda: mcp_server.convert_eml(str(link)),
        lambda: mcp_server.convert_eml(str(link), output_path=str(tmp_path / "out.md")),
        lambda: mcp_server.convert_eml_to_bundle(str(link), bundle_root=str(tmp_path / "bundles")),
        lambda: mcp_server.get_diagnostics(str(link)),
    ):
        real_resolve = Path.resolve
        calls = 0

        def swapped_resolve(self: Path, strict: bool = False) -> Path:
            nonlocal calls
            if self == link or self == eml:
                calls += 1
                return eml if calls == 1 else emlx
            return real_resolve(self, strict=strict)

        with patch.object(Path, "resolve", swapped_resolve):
            with pytest.raises(mcp_server.ToolError, match="Expected a .eml file"):
                call()
    assert not (tmp_path / "out.md").exists()
    assert not (tmp_path / "bundles").exists() or list((tmp_path / "bundles").iterdir()) == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX O_NOFOLLOW symlink open check")
def test_mcp_single_file_rejects_open_time_symlink_swap_to_emlx(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mcp_server = pytest.importorskip("dead_letter.backend.mcp_server")
    emlx = _write(root / "secret.emlx")

    for label, call_factory in (
        ("render", lambda path: mcp_server.convert_eml(str(path))),
        ("disk", lambda path: mcp_server.convert_eml(str(path), output_path=str(tmp_path / "out.md"))),
        ("bundle", lambda path: mcp_server.convert_eml_to_bundle(str(path), bundle_root=str(tmp_path / "bundles"))),
        ("diagnostics", lambda path: mcp_server.get_diagnostics(str(path))),
    ):
        victim = _write(root / f"victim-{label}.eml", MESSAGE)
        real_open = _pipeline._open_regular_file
        swapped = False

        def swap_before_open(path: str | Path, **kwargs: Any) -> Any:
            nonlocal swapped
            if not swapped and Path(path) == victim:
                swapped = True
                victim.unlink()
                _symlink(victim, emlx)
            return real_open(path, **kwargs)

        with monkeypatch.context() as patch_ctx:
            patch_ctx.setattr(_pipeline, "_open_regular_file", swap_before_open)
            with pytest.raises(mcp_server.ToolError, match="Expected a .eml file"):
                call_factory(victim)
        assert swapped
    assert not (tmp_path / "out.md").exists()
    assert not (tmp_path / "bundles").exists() or list((tmp_path / "bundles").iterdir()) == []


class _Document:
    def __init__(self, **fields: Any) -> None:
        self.__dict__.update(fields)
        self.text = fields.get("text") or fields.get("page_content")


@pytest.fixture
def frameworks(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The adapters, loaded against minimal doubles of their frameworks."""
    from dead_letter.integrations import langchain, llamaindex

    def document(text: str | None = None, **fields: Any) -> _Document:
        return _Document(**({"text": text} if text is not None else {}), **fields)

    doubles: dict[str, dict[str, Any]] = {
        "langchain_core": {},
        "langchain_core.document_loaders": {"BaseLoader": object, "BaseBlobParser": object},
        "langchain_core.documents": {"Document": document},
        "llama_index": {},
        "llama_index.core": {},
        "llama_index.core.readers": {},
        "llama_index.core.readers.base": {"BaseReader": object},
        "llama_index.core.schema": {"Document": document},
    }
    with pytest.MonkeyPatch.context() as patch:
        for name, attributes in doubles.items():
            module = ModuleType(name)
            vars(module).update(attributes)
            patch.setitem(sys.modules, name, module)
        yield importlib.reload(langchain), importlib.reload(llamaindex)
    importlib.reload(langchain)
    importlib.reload(llamaindex)


def test_framework_loaders_ignore_emlx(frameworks: Any, root: Path) -> None:
    langchain, llamaindex = frameworks
    _write(root / "a.eml", MESSAGE)
    emlx = _write(root / "b.emlx")
    for load in (
        lambda path: list(langchain.DeadLetterLoader(path).lazy_load()),
        lambda path: list(llamaindex.DeadLetterReader().lazy_load_data(path)),
    ):
        documents = load(root)
        assert len(documents) == 1 and "Hello from Apple Mail." in documents[0].text
        with pytest.raises(ValueError, match="Cannot tell the format"):
            load(emlx)

    alias = root / "alias.eml"
    _symlink(alias, emlx)
    for load in (
        lambda path: list(langchain.DeadLetterLoader(path).lazy_load()),
        lambda path: list(llamaindex.DeadLetterReader().lazy_load_data(path)),
    ):
        with pytest.raises(ValueError, match="Cannot tell the format"):
            load(alias)
