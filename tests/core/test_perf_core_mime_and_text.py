"""Regression tests for CORE-01, CORE-02, CORE-12, and CORE-13 optimizations."""

from __future__ import annotations

import base64
from email import policy
from email.message import EmailMessage, Message
from email.parser import BytesParser
from importlib import metadata
from pathlib import Path
import re
import time
from types import SimpleNamespace

import pytest
import yaml

import dead_letter.core.mime as mime_module
import dead_letter.core.render as render_module
import dead_letter.core.snapshot as snapshot_module
from dead_letter.core.mime import parse_eml_bytes
from dead_letter.core.render import render_markdown, serialize_markdown
from dead_letter.core.snapshot import _RUNTIME_PACKAGES, _normalization_json, _options, read_snapshot
from dead_letter.core.text_conversation import (
    _INDENT_SENTINEL_PREFIX,
    _INDENT_SENTINEL_SUFFIX,
    _indentation_sentinel,
    segment_text_conversation,
)
from dead_letter.core.types import ParsedEmail, ThreadedContent, Zone, ZoneKind


def _mailparser_without_attachments(monkeypatch: pytest.MonkeyPatch) -> None:
    original_parse = mime_module.mailparser.parse_from_bytes

    def parse_without_attachments(raw: bytes) -> SimpleNamespace:
        parsed = original_parse(raw)
        return SimpleNamespace(
            subject=parsed.subject,
            from_=parsed.from_,
            date=parsed.date,
            headers=parsed.headers,
            text_plain=parsed.text_plain,
            body=parsed.body,
            text_html=parsed.text_html,
            defects=getattr(parsed, "defects", []),
            attachments=[],
        )

    monkeypatch.setattr(mime_module.mailparser, "parse_from_bytes", parse_without_attachments)


def _attachment_heavy_eml_bytes(count: int = 12) -> bytes:
    message = EmailMessage(policy=policy.SMTP)
    message["From"] = "alice@example.com"
    message["To"] = "bob@example.com"
    message["Subject"] = "Attachment heavy"
    message["Date"] = "Mon, 28 Sep 2026 12:00:00 +0000"
    message.set_content("Outer plain body.")
    message.add_alternative("<p>Outer html body.</p>", subtype="html")
    for idx in range(count):
        message.add_attachment(
            f"payload-{idx}".encode("utf-8"),
            maintype="application",
            subtype="octet-stream",
            filename=f"file-{idx}.bin",
            cte="base64",
        )
    return message.as_bytes()


def _mixed_stdlib_fallback_eml_bytes() -> bytes:
    message = EmailMessage(policy=policy.SMTP)
    message["From"] = "alice@example.com"
    message["To"] = "bob@example.com"
    message["Subject"] = "Mixed stdlib attachments"
    message["Date"] = "Mon, 28 Sep 2026 12:00:00 +0000"
    message.set_content('<p>Body <img src="cid:logo1"></p>', subtype="html")
    message.add_related(
        b"\x89PNG\r\n\x1a\nPNGDATA",
        maintype="image",
        subtype="png",
        cid="<logo1>",
        filename="logo.png",
        disposition="inline",
        cte="base64",
    )
    message.add_attachment(
        b"",
        maintype="application",
        subtype="octet-stream",
        filename="empty.bin",
        cte="base64",
    )
    message.add_attachment(
        b"regular-bytes",
        maintype="application",
        subtype="octet-stream",
        filename="report.bin",
        cte="base64",
    )
    message.add_attachment(
        (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "BEGIN:VEVENT\r\n"
            "SUMMARY:Sync\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        ).encode("utf-8"),
        maintype="text",
        subtype="calendar",
        filename="invite.ics",
        cte="base64",
    )
    return message.as_bytes()


# --- CORE-01: O(L) indentation sentinel selection ---


def test_core01_adversarial_10k_sentinels_finish_fast_and_preserve_semantics() -> None:
    lines = [
        f"  {_INDENT_SENTINEL_PREFIX}{i}{_INDENT_SENTINEL_SUFFIX}"
        for i in range(10_000)
    ]
    body = "  Indented lead\n" + "\n".join(lines)
    text = f"{body}\n\nOn Thu someone wrote:\n>   Quoted indented line"

    elapsed_samples = []
    for _ in range(2):
        started = time.perf_counter()
        result = segment_text_conversation(text)
        elapsed_samples.append(time.perf_counter() - started)
    elapsed = min(elapsed_samples)

    assert elapsed < 1.0, f"adversarial sentinel input took {elapsed:.3f}s"
    assert result.zones[0].kind is ZoneKind.BODY
    assert result.zones[0].content.startswith("Indented lead\n") or "  Indented lead" in result.zones[0].content
    assert f"  {_INDENT_SENTINEL_PREFIX}0{_INDENT_SENTINEL_SUFFIX}" in result.zones[0].content
    assert f"  {_INDENT_SENTINEL_PREFIX}9999{_INDENT_SENTINEL_SUFFIX}" in result.zones[0].content
    assert any(
        zone.kind is ZoneKind.QUOTED and "  Quoted indented line" in zone.content
        for zone in result.zones
    )


def test_core01_huge_digit_sentinel_does_not_trigger_int_conversion_limit() -> None:
    huge_digits = "9" * 5_000
    text = (
        f"{_INDENT_SENTINEL_PREFIX}0{_INDENT_SENTINEL_SUFFIX}\n"
        f"{_INDENT_SENTINEL_PREFIX}{huge_digits}{_INDENT_SENTINEL_SUFFIX}\n"
        "  keep my indent\n\n"
        "On Thu someone wrote:\n>   older line"
    )

    sentinel = _indentation_sentinel(text)
    assert sentinel not in text

    result = segment_text_conversation(text)
    assert result.zones[0].kind is ZoneKind.BODY
    assert huge_digits in result.zones[0].content
    assert "  keep my indent" in result.zones[0].content
    assert any(
        zone.kind is ZoneKind.QUOTED and "  older line" in zone.content
        for zone in result.zones
    )


def test_core01_uncollided_text_uses_default_sentinel_and_preserves_indent() -> None:
    text = "Hello\n    nested bullet\n\nOn Thu someone wrote:\n>   quoted indent"
    assert _indentation_sentinel(text) == f"{_INDENT_SENTINEL_PREFIX}0{_INDENT_SENTINEL_SUFFIX}"
    result = segment_text_conversation(text)
    assert "    nested bullet" in result.zones[0].content
    assert any(zone.kind is ZoneKind.QUOTED and "  quoted indent" in zone.content for zone in result.zones)


# --- CORE-02: Single stdlib BytesParser parse + deferred/lazy decoding ---


@pytest.mark.parametrize("attachment_count", [0, 20])
@pytest.mark.parametrize("stdlib_wins", [False, True])
def test_core02_parse_eml_bytes_calls_stdlib_parsebytes_at_most_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, attachment_count: int, stdlib_wins: bool
) -> None:
    if attachment_count == 0:
        msg = EmailMessage(policy=policy.SMTP)
        msg["From"] = "alice@example.com"
        msg["To"] = "bob@example.com"
        msg["Subject"] = "Normal message"
        msg.set_content("Plain body.")
        msg.add_alternative("<p>HTML body.</p>", subtype="html")
        raw = msg.as_bytes()
    else:
        raw = _attachment_heavy_eml_bytes(attachment_count)

    if stdlib_wins:
        _mailparser_without_attachments(monkeypatch)

    stdlib_parse_calls = 0
    total_parse_calls = 0
    original_parsebytes = BytesParser.parsebytes

    def counting_parsebytes(self: BytesParser, data: bytes, *args: object, **kwargs: object) -> Message:
        nonlocal stdlib_parse_calls, total_parse_calls
        total_parse_calls += 1
        if isinstance(self.parser.policy, policy.EmailPolicy):
            stdlib_parse_calls += 1
        return original_parsebytes(self, data, *args, **kwargs)

    monkeypatch.setattr(BytesParser, "parsebytes", counting_parsebytes)

    parsed = parse_eml_bytes(
        raw,
        source=tmp_path / "sample.eml",
        include_attachment_payloads=False,
        include_inline_data_uris=False,
    )
    assert stdlib_parse_calls == 1
    assert total_parse_calls == 2
    assert len(parsed.attachments) == attachment_count


def test_core02_deferred_body_decode_skipped_without_embedded_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _attachment_heavy_eml_bytes(2)
    decode_calls = 0
    original_decode = mime_module._decode_text_part

    def counting_decode(part: Message) -> str:
        nonlocal decode_calls
        decode_calls += 1
        return original_decode(part)

    monkeypatch.setattr(mime_module, "_decode_text_part", counting_decode)

    parsed = parse_eml_bytes(
        raw,
        source=tmp_path / "no-embedded.eml",
        include_attachment_payloads=False,
        include_inline_data_uris=False,
    )
    assert decode_calls == 0
    assert "Outer plain body." in parsed.text_body
    assert parsed.html_body is not None and "Outer html body." in parsed.html_body


def test_core02_mailparser_win_skips_stdlib_attachment_payload_decoding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _attachment_heavy_eml_bytes(5)
    encode_calls: list[str] = []
    decode_payload_filenames: list[str] = []
    original_encode = mime_module._encode_stdlib_part_payload
    original_get_payload = Message.get_payload

    def spy_encode(part: Message, *, charset: str) -> str:
        encode_calls.append(str(part.get_filename() or ""))
        return original_encode(part, charset=charset)

    def spy_get_payload(self: Message, i: int | None = None, decode: bool = False) -> object:
        if decode and (self.get_filename() or self.get_content_disposition() == "attachment"):
            decode_payload_filenames.append(str(self.get_filename() or ""))
        return original_get_payload(self, i=i, decode=decode)

    monkeypatch.setattr(mime_module, "_encode_stdlib_part_payload", spy_encode)
    monkeypatch.setattr(Message, "get_payload", spy_get_payload)

    parsed = parse_eml_bytes(
        raw,
        source=tmp_path / "mailparser-wins.eml",
        include_attachment_payloads=False,
        include_inline_data_uris=False,
    )

    assert len(parsed.attachments) == 5
    assert parsed.attachment_parts == []
    assert encode_calls == []
    assert decode_payload_filenames == []


def test_core02_stdlib_fallback_decodes_only_needed_payloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _mixed_stdlib_fallback_eml_bytes()
    _mailparser_without_attachments(monkeypatch)

    # 1) include_attachment_payloads=False, include_inline_data_uris=False -> only text/calendar decoded
    decoded_files: list[str] = []
    original_encode = mime_module._encode_stdlib_part_payload

    def spy_encode(part: Message, *, charset: str) -> str:
        decoded_files.append(str(part.get_filename() or ""))
        return original_encode(part, charset=charset)

    monkeypatch.setattr(mime_module, "_encode_stdlib_part_payload", spy_encode)

    cal_only = parse_eml_bytes(
        raw,
        source=tmp_path / "stdlib-cal-only.eml",
        include_attachment_payloads=False,
        include_inline_data_uris=False,
    )
    assert cal_only.attachments == ["logo.png", "empty.bin", "report.bin", "invite.ics"]
    assert cal_only.attachment_parts == []
    assert cal_only.inline_cid_to_data_uri == {}
    assert len(cal_only.calendar_parts) == 1
    assert "SUMMARY:Sync" in cal_only.calendar_parts[0]
    assert decoded_files == ["invite.ics"]
    assert any(d.code == "attachment_parser_disagreement" for d in cal_only.defects)

    # 2) include_inline_data_uris=True, include_attachment_payloads=False -> logo.png + invite.ics
    decoded_files.clear()
    with_cids = parse_eml_bytes(
        raw,
        source=tmp_path / "stdlib-cids.eml",
        include_attachment_payloads=False,
        include_inline_data_uris=True,
    )
    assert with_cids.attachment_parts == []
    expected_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nPNGDATA").decode("ascii")
    assert with_cids.inline_cid_to_data_uri == {
        "logo1": f"data:image/png;base64,{expected_b64}"
    }
    assert decoded_files == ["logo.png", "invite.ics"]

    # 3) include_attachment_payloads=True -> all parts including zero-byte empty.bin
    decoded_files.clear()
    full = parse_eml_bytes(
        raw,
        source=tmp_path / "stdlib-full.eml",
        include_attachment_payloads=True,
        include_inline_data_uris=False,
    )
    assert [(part.filename, part.payload) for part in full.attachment_parts] == [
        ("logo.png", b"\x89PNG\r\n\x1a\nPNGDATA"),
        ("empty.bin", b""),
        ("report.bin", b"regular-bytes"),
        ("invite.ics", full.calendar_parts[0].encode("utf-8")),
    ]
    assert decoded_files == ["logo.png", "empty.bin", "report.bin", "invite.ics"]


def test_core02_embedded_rfc822_outer_body_isolation_preserved(tmp_path: Path) -> None:
    inner = EmailMessage()
    inner["From"] = "carol@example.org"
    inner["Subject"] = "Inner secret"
    inner.set_content("INNER PLAIN MUST NOT LEAK")
    inner.add_alternative("<p>INNER HTML MUST NOT LEAK</p>", subtype="html")

    outer = EmailMessage()
    outer["From"] = "alice@example.com"
    outer["To"] = "bob@example.com"
    outer["Subject"] = "Outer wrapper"
    outer.set_content("OUTER PLAIN BODY")
    outer.add_alternative("<p>OUTER HTML BODY</p>", subtype="html")
    outer.add_attachment(inner)

    parsed = parse_eml_bytes(outer.as_bytes(policy=policy.default), source=tmp_path / "outer.eml")

    assert "OUTER PLAIN BODY" in parsed.text_body
    assert parsed.html_body is not None and "OUTER HTML BODY" in parsed.html_body
    assert "INNER PLAIN" not in parsed.text_body
    assert "INNER HTML" not in parsed.html_body
    assert parsed.attachments == ["inner-secret.eml"]
    assert len(parsed.attachment_parts) == 1
    assert parsed.attachment_parts[0].content_type == "message/rfc822"


# --- CORE-13: Cached runtime package versions in snapshot normalization ---


def test_core13_normalization_json_caches_package_version_lookups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eml_path = tmp_path / "snap.eml"
    eml_path.write_bytes(
        b"From: alice@example.com\r\n"
        b"To: bob@example.com\r\n"
        b"Subject: Snapshot cache test\r\n"
        b"Date: Tue, 02 Jan 2001 10:30:00 -0500\r\n"
        b"\r\n"
        b"Hello snapshot.\r\n"
    )

    calls: list[str] = []
    real_version = metadata.version

    def spy_version(package_name: str) -> str:
        calls.append(package_name)
        if package_name == "selectolax":
            raise metadata.PackageNotFoundError(package_name)
        return real_version(package_name)

    snapshot_module._dependency_versions.cache_clear()
    monkeypatch.setattr(snapshot_module.metadata, "version", spy_version)
    try:
        opts = _options()
        first_json = _normalization_json(opts)
        second_json = _normalization_json(opts)
        snap1 = read_snapshot(eml_path)
        snap2 = read_snapshot(eml_path)

        assert calls == list(_RUNTIME_PACKAGES)
        assert first_json == second_json == snap1.normalization_json == snap2.normalization_json
        assert snap1.normalization["runtime_packages"]["selectolax"] is None
        assert set(snap1.normalization["runtime_packages"]) == set(_RUNTIME_PACKAGES)
    finally:
        snapshot_module._dependency_versions.cache_clear()


# --- CORE-12: CSafeDumper front matter serialization parity ---


def test_core12_serialize_markdown_matches_safe_dump_on_unicode_multiline_and_specials() -> None:
    parsed = ParsedEmail(
        source=Path("/tmp/café-report.eml"),
        subject='Re: [URGENT] Café ☕ — "quoted" & #tag: 100% --- ok',
        sender="alice+work@example.com",
        date="2026-03-05T10:30:00+00:00",
        text_body="Body text.",
        html_body=None,
        headers={
            "From": "Alice <alice+work@example.com>",
            "Subject": "Line 1\nLine 2\n  indented: yes",
            "X-Yaml-Edge": "true",
            "X-Brackets": "[a, b] {c: d}",
            "X-Empty": "",
        },
        attachments=["東京-2026.pdf", "-leading-dash.txt", "colon: name.csv"],
        attachment_parts=[],
        inline_cid_to_filename={},
        inline_cid_to_data_uri={},
        calendar_parts=[],
    )
    threaded = ThreadedContent(zones=[Zone(kind=ZoneKind.BODY, content="Body text.")])
    rendered = render_markdown(
        parsed,
        threaded,
        attachment_files=["attachments/東京-2026.pdf"],
        calendar_summaries=["Réunion 会議: Q1 #review"],
        include_all_headers=True,
    )

    assert render_module._YAML_DUMPER is getattr(yaml, "CSafeDumper", yaml.SafeDumper)

    serialized = serialize_markdown(rendered)
    expected_yaml = yaml.safe_dump(
        rendered.front_matter, sort_keys=False, allow_unicode=True
    ).strip()
    assert serialized == f"---\n{expected_yaml}\n---\n\nBody text.\n"

    parsed_front_matter = yaml.safe_load(serialized.split("---\n", 2)[1])
    assert parsed_front_matter == rendered.front_matter


def test_core12_serialize_markdown_handles_lone_surrogates_via_safe_dumper_fallback() -> None:
    # REV-02 regression: libyaml CSafeDumper raises UnicodeEncodeError on lone
    # surrogates (e.g. surrogateescape non-UTF-8 filenames or malformed addresses);
    # serialize_markdown must fall back to pure-Python SafeDumper cleanly.
    rendered = render_module.RenderedMarkdown(
        front_matter={
            "source": "non-utf8-\udcff.eml",
            "sender": "user\udcfe@example.com",
            "subject": "Plain",
        },
        body="Body text.",
    )
    serialized = serialize_markdown(rendered)
    expected_yaml = yaml.safe_dump(
        rendered.front_matter, sort_keys=False, allow_unicode=True
    ).strip()
    assert serialized == f"---\n{expected_yaml}\n---\n\nBody text.\n"
    assert r"\uDCFF" in serialized or r"\udcff" in serialized.lower()



def _calendar_eml_bytes(ics: str) -> bytes:
    message = EmailMessage(policy=policy.SMTP)
    message["From"] = "alice@example.com"
    message["To"] = "bob@example.com"
    message["Subject"] = "Invite"
    message["Date"] = "Mon, 28 Sep 2026 12:00:00 +0000"
    message.set_content("Plain body.")
    message.add_attachment(
        ics.encode("utf-8"), maintype="text", subtype="calendar", filename="invite.ics"
    )
    return bytes(message)


_SMALL_ICS = (
    "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
    "DTSTART:20260306T140000Z\r\nSUMMARY:Sync\r\n"
    "END:VEVENT\r\nEND:VCALENDAR\r\n"
)


def test_i321_disabled_calendar_summary_skips_calendar_decode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dead_letter.core import _pipeline
    from dead_letter.core.types import ConvertOptions

    source = tmp_path / "invite.eml"
    source.write_bytes(_calendar_eml_bytes(_SMALL_ICS))
    calls: list[int] = []
    original = mime_module.extract_calendar_parts

    def spy(raw_attachments):
        calls.append(len(raw_attachments))
        return original(raw_attachments)

    monkeypatch.setattr(mime_module, "extract_calendar_parts", spy)

    _result, disabled, rendered_off, _diag = _pipeline._build_rendered_markdown(
        source, ConvertOptions(no_calendar_summary=True)
    )
    assert calls == []
    assert disabled.calendar_parts == []
    assert "calendar" not in rendered_off.front_matter

    _result, enabled, rendered_on, _diag = _pipeline._build_rendered_markdown(
        source, ConvertOptions()
    )
    assert calls == [1]
    assert rendered_on.front_matter["calendar"] == ["Sync (2026-03-06T14:00:00+00:00)"]
    # The calendar part is listed and written exactly as before either way.
    assert disabled.attachments == enabled.attachments == ["invite.ics"]
    assert rendered_off.front_matter["attachments"] == rendered_on.front_matter["attachments"]
    assert [(p.filename, p.payload) for p in disabled.attachment_parts] == [
        (p.filename, p.payload) for p in enabled.attachment_parts
    ]


def test_i321_stdlib_fallback_skips_calendar_payload_when_not_summarized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _mixed_stdlib_fallback_eml_bytes()
    _mailparser_without_attachments(monkeypatch)
    decoded_files: list[str] = []
    original_encode = mime_module._encode_stdlib_part_payload

    def spy_encode(part: Message, *, charset: str) -> str:
        decoded_files.append(str(part.get_filename() or ""))
        return original_encode(part, charset=charset)

    monkeypatch.setattr(mime_module, "_encode_stdlib_part_payload", spy_encode)

    parsed = parse_eml_bytes(
        raw,
        source=tmp_path / "stdlib-no-cal.eml",
        include_attachment_payloads=False,
        include_inline_data_uris=False,
        include_calendar_parts=False,
    )
    assert parsed.attachments == ["logo.png", "empty.bin", "report.bin", "invite.ics"]
    assert parsed.calendar_parts == []
    assert decoded_files == []


def test_i321_oversized_calendar_keeps_attachment_and_warns(tmp_path: Path) -> None:
    from dead_letter.core import _pipeline
    from dead_letter.core.calendar import MAX_CALENDAR_PARSE_BYTES
    from dead_letter.core.types import ConvertOptions

    big = _SMALL_ICS.replace("SUMMARY:Sync", "SUMMARY:Sync\r\nDESCRIPTION:" + "d" * MAX_CALENDAR_PARSE_BYTES)
    source = tmp_path / "big-invite.eml"
    source.write_bytes(_calendar_eml_bytes(big))

    _result, parsed, rendered, diagnostics = _pipeline._build_rendered_markdown(
        source, ConvertOptions()
    )

    assert "calendar" not in rendered.front_matter
    assert parsed.attachments == ["invite.ics"]
    assert rendered.front_matter["attachments"] == ["invite.ics"]
    assert diagnostics is not None
    codes = [warning["code"] for warning in diagnostics["warnings"]]
    assert codes == ["calendar_summary_skipped"]
    assert diagnostics["state"] == "degraded"


def test_i321_snapshot_skips_calendar_decode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "invite.eml"
    source.write_bytes(_calendar_eml_bytes(_SMALL_ICS))
    calls: list[int] = []
    original = mime_module.extract_calendar_parts

    def spy(raw_attachments):
        calls.append(len(raw_attachments))
        return original(raw_attachments)

    monkeypatch.setattr(mime_module, "extract_calendar_parts", spy)

    snapshot = read_snapshot(source)

    assert calls == []
    assert snapshot.attachment_count == 1
    assert "Sync" not in snapshot.diagnostics_json


# --- CORE-12 L1: C fast path must stay byte-identical to yaml.safe_dump ---


def _expected_document(front_matter: dict, body: str = "Body text.") -> str:
    expected_yaml = yaml.safe_dump(front_matter, sort_keys=False, allow_unicode=True).strip()
    return f"---\n{expected_yaml}\n---\n\n{body}\n"


def test_core12_serialize_markdown_keeps_non_bmp_characters_raw_like_safe_dump() -> None:
    # LibYAML double-quotes and escapes every character above U+FFFF even with
    # allow_unicode=True; the pure-Python emitter writes it raw.
    front_matter = {
        "subject": "Lunch \U0001F355 Friday",
        "attachments": ["menu-\U0001F355.pdf", "\U00010348-gothic.txt"],
    }
    rendered = render_module.RenderedMarkdown(front_matter=front_matter, body="Body text.")

    serialized = serialize_markdown(rendered)

    assert serialized == _expected_document(front_matter)
    assert "subject: Lunch \U0001F355 Friday\n" in serialized
    assert "- menu-\U0001F355.pdf\n" in serialized
    assert "\\U0001F355" not in serialized


# NEL, LS and PS are written raw by safe_dump, which loses NEL on reload; the
# front matter escapes them instead (tests/core/test_front_matter_line_breaks.py).
@pytest.mark.parametrize(
    "risky",
    ["\ufeff", "\t", "\r", "\\", '"'],
    ids=["bom", "tab", "cr", "backslash", "double-quote"],
)
def test_core12_serialize_markdown_matches_safe_dump_on_emitter_divergent_characters(risky: str) -> None:
    front_matter = {
        "subject": f"before {risky} after",
        "headers": {f"X-Key{risky}Name": f"{risky}leading", "plain": f"trailing{risky}"},
        "attachments": [f"file{risky}.txt"],
    }
    rendered = render_module.RenderedMarkdown(front_matter=front_matter, body="Body text.")

    serialized = serialize_markdown(rendered)

    assert serialized == _expected_document(front_matter)


def test_core12_convert_writes_encoded_emoji_subject_unescaped(tmp_path: Path) -> None:
    from dead_letter import convert

    source = tmp_path / "lunch.eml"
    source.write_bytes(
        b"From: Ana <ana@example.com>\r\n"
        b"To: Bo <bo@example.com>\r\n"
        b"Subject: =?utf-8?q?Lunch_=F0=9F=8D=95_Friday?=\r\n"
        b"Date: Fri, 4 Dec 2026 10:00:00 +0000\r\n"
        b"Message-ID: <1@example.com>\r\n"
        b"MIME-Version: 1.0\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n"
        b"\r\n"
        b"See you there.\r\n"
    )
    output = tmp_path / "out"
    output.mkdir()

    result = convert(source, output=output)

    assert result.success, result.error
    assert result.output is not None
    front_matter_lines = result.output.read_text(encoding="utf-8").split("---\n", 2)[1].splitlines()
    assert "subject: Lunch \U0001F355 Friday" in front_matter_lines


_LINE_BREAK_RE = re.compile("[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]")


def _has_line_break(value: object) -> bool:
    if isinstance(value, str):
        return _LINE_BREAK_RE.search(value) is not None
    if isinstance(value, dict):
        return any(_has_line_break(key) or _has_line_break(item) for key, item in value.items())
    if isinstance(value, list):
        return any(_has_line_break(item) for item in value)
    return False


def test_core12_serialize_markdown_matches_safe_dump_on_seeded_generated_mappings() -> None:
    import random

    rng = random.Random(20261204)
    pool = list("abc XYZ:-#',[]{}&*!|>%@`?=~.<") + [
        "\n", "\t", "\r", "  ", "\\", '"', "\x07", "\x7f", "\x85", "\u00a0", "\u00ad",
        "\u00e9", "\u0301", "\u200b", "\u2028", "\u2029", "\u202e", "\u3000", "\u4e2d",
        "\u6587", "\ue000", "\ufeff", "\uff21", "\ufffd", "\ufffe", "\U0001F355",
        "\U0001F600", "\U00010348",
    ]
    words = [
        "Re:", "FW:", "invoice", "caf\u00e9", "\u4e2d\u6587\u90ae\u4ef6", "e\u0301t\u0301e\u0301",
        "2026-12-04", "null", "true", "- item", "a: b", "#tag", "x" * 90,
        "\u65e5\u672c\u8a9e" * 20, "\u00fc" * 70, "wrap " * 30, "Lunch \U0001F355",
    ]

    def text() -> str:
        if rng.random() < 0.4:
            return " ".join(rng.choice(words) for _ in range(rng.choice([1, 4, 12, 30])))
        return "".join(rng.choice(pool) for _ in range(rng.choice([1, 3, 8, 40, 130])))

    unescaped_documents = 0
    for index in range(2000):
        value = text()
        front_matter = {
            "subject": value,
            "from": {"name": value[:17], "email": "a@example.com"},
            "to": [value[: len(value) // 2], text()],
            "headers": {text()[:20] or "k": text()},
            "attachments": [{"filename": value[:40], "size": index}],
            "flag": bool(index % 2),
            "none": None,
        }
        rendered = render_module.RenderedMarkdown(front_matter=front_matter, body="Body text.")
        expected = _expected_document(front_matter)
        serialized = serialize_markdown(rendered)
        if not _has_line_break(front_matter):
            assert serialized == expected, repr(front_matter)
        else:
            # Values holding a line break are double-quoted and escaped instead.
            block = serialized.split("---\n", 2)[1]
            assert yaml.safe_load(block) == front_matter, repr(front_matter)
            assert block.splitlines() == block.split("\n")[:-1], repr(front_matter)
        if "\\" not in expected and '"' not in expected:
            unescaped_documents += 1
    # The generator must produce both escaped and unescaped documents.
    assert 100 < unescaped_documents < 1900


@pytest.mark.skipif(not hasattr(yaml, "CSafeDumper"), reason="LibYAML CSafeDumper unavailable")
def test_core12_serialize_markdown_uses_c_dumper_for_ascii_and_bmp_front_matter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    front_matter = {
        "subject": "Re: Caf\u00e9 \u2615 \u6771\u4eac report: Q1 #review",
        "from": {"name": "Ana", "email": "ana@example.com"},
        "attachments": ["\u6771\u4eac-2026.pdf", "colon: name.csv"],
        "headers": {"Subject": "[a, b] {c: d} 100% --- ok", "X-Long": "wrap " * 30},
    }
    expected = _expected_document(front_matter)

    def _unexpected_safe_dump(*args: object, **kwargs: object) -> str:
        raise AssertionError("pure-Python SafeDumper used for front matter the C dumper handles")

    monkeypatch.setattr(render_module, "_SafeFrontMatterDumper", _unexpected_safe_dump)
    rendered = render_module.RenderedMarkdown(front_matter=front_matter, body="Body text.")

    assert serialize_markdown(rendered) == expected
