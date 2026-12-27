from __future__ import annotations

import base64
import quopri
from pathlib import Path

import pytest
import yaml

from dead_letter.core import ConvertOptions, convert_dir
from dead_letter.core._pipeline import convert_to_bundle_with_diagnostics
from dead_letter.core.calendar import summarize_calendar_parts
from dead_letter.core.mbox_import import convert_mbox
from dead_letter.core.mime import parse_eml_bytes


def test_summarize_calendar_parts_extracts_event_summary() -> None:
    ics = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:fixture-event-1
DTSTART:20260306T140000Z
DTEND:20260306T143000Z
SUMMARY:Fixture Meeting
END:VEVENT
END:VCALENDAR
"""

    summaries = summarize_calendar_parts([ics])

    assert len(summaries) == 1
    assert "Fixture Meeting" in summaries[0]
    assert "2026-03-06" in summaries[0]


def test_summarize_calendar_parts_ignores_invalid_payloads() -> None:
    summaries = summarize_calendar_parts(["not-an-ics"])

    assert summaries == []


def test_summarize_calendar_parts_does_not_read_a_path_from_mail(tmp_path) -> None:
    # icalendar before 7.3.1 read a single-line str argument as a file path.
    local = tmp_path / "local.ics"
    local.write_bytes(
        b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
        b"SUMMARY:Local file event\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )

    assert summarize_calendar_parts([str(local)]) == []


def test_summarize_calendar_parts_keeps_non_ascii_summary() -> None:
    ics = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
        "DTSTART:20260306T140000Z\r\nSUMMARY:Réunion 会議\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    )

    assert summarize_calendar_parts([ics]) == ["Réunion 会議 (2026-03-06T14:00:00+00:00)"]


def test_summarize_calendar_parts_passes_bytes_to_the_parser(monkeypatch) -> None:
    # bytes are never read as a path by any icalendar release; keep the
    # caller's safeguard even though the locked parser no longer needs it.
    from dead_letter.core import calendar as calendar_module

    seen: list[object] = []
    original = calendar_module.Calendar.from_ical

    def recording(data, *args, **kwargs):
        seen.append(data)
        return original(data, *args, **kwargs)

    monkeypatch.setattr(calendar_module.Calendar, "from_ical", recording)

    summarize_calendar_parts(["/tmp/not-read.ics"])

    assert seen and all(isinstance(item, bytes) for item in seen)



def _ics_with_description(size: int) -> str:
    return (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
        "DTSTART:20260306T140000Z\r\nSUMMARY:Capped\r\n"
        f"DESCRIPTION:{'d' * size}\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    )


def test_calendar_part_over_byte_cap_is_not_parsed(monkeypatch) -> None:
    from dead_letter.core import calendar as calendar_module

    cap = calendar_module.MAX_CALENDAR_PARSE_BYTES
    assert cap == 2 * 1024 * 1024
    parsed_sizes: list[int] = []
    original = calendar_module.Calendar.from_ical

    def recording(data, *args, **kwargs):
        parsed_sizes.append(len(data))
        return original(data, *args, **kwargs)

    monkeypatch.setattr(calendar_module.Calendar, "from_ical", recording)
    envelope = len(_ics_with_description(0).encode())
    at_cap = _ics_with_description(cap - envelope)
    over_cap = _ics_with_description(cap - envelope + 1)
    assert len(at_cap.encode()) == cap

    summaries, oversized = calendar_module.summarize_calendar_parts_within_cap([at_cap, over_cap])

    assert summaries == ["Capped (2026-03-06T14:00:00+00:00)"]
    assert oversized == 1
    assert parsed_sizes == [cap]
    assert summarize_calendar_parts([over_cap]) == []


def test_calendar_cap_counts_encoded_bytes_not_characters() -> None:
    from dead_letter.core import calendar as calendar_module

    # Three UTF-8 bytes per character: under the cap in characters, over in bytes.
    wide = _ics_with_description(0).replace(
        "DESCRIPTION:", "DESCRIPTION:" + "会" * (calendar_module.MAX_CALENDAR_PARSE_BYTES // 3 + 1)
    )
    assert len(wide) < calendar_module.MAX_CALENDAR_PARSE_BYTES
    assert calendar_module.summarize_calendar_parts_within_cap([wide]) == ([], 1)


def _ics_event(*lines: str, component: str = "VEVENT") -> str:
    body = "".join(f"{line}\r\n" for line in lines)
    return (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:x\r\n"
        f"BEGIN:{component}\r\nUID:1\r\nSUMMARY:Standup\r\n{body}"
        f"END:{component}\r\nEND:VCALENDAR\r\n"
    )


@pytest.mark.parametrize(
    ("lines", "expected", "unreadable"),
    [
        (("DTSTART:notadate",), "Standup", 1),
        (("DTSTART:2024-01-01",), "Standup", 1),
        (
            ("DTSTART:20240101T100000Z", "DTEND:tomorrow"),
            "Standup (2024-01-01T10:00:00+00:00)",
            1,
        ),
        (("DTSTART:notadate", "DTEND:20240101T110000Z"), "Standup", 1),
        (("DTSTART:notadate", "DTEND:tomorrow"), "Standup", 2),
    ],
)
def test_unreadable_event_dates_are_omitted_and_counted(lines, expected, unreadable) -> None:
    from dead_letter.core import calendar as calendar_module

    result = calendar_module.summarize_calendar_parts_with_skips([_ics_event(*lines)])

    assert result == ([expected], 0, unreadable)
    assert summarize_calendar_parts([_ics_event(*lines)]) == [expected]


def test_readable_and_absent_dates_are_not_counted_as_unreadable() -> None:
    from dead_letter.core import calendar as calendar_module

    parts = [
        _ics_event("DTSTART:20240101T100000Z", "DTEND:20240101T110000Z"),
        _ics_event(),
    ]

    assert calendar_module.summarize_calendar_parts_with_skips(parts) == (
        ["Standup (2024-01-01T10:00:00+00:00 -> 2024-01-01T11:00:00+00:00)", "Standup"],
        0,
        0,
    )


def test_unreadable_date_in_one_event_keeps_other_events() -> None:
    from dead_letter.core import calendar as calendar_module

    broken = _ics_event("DTSTART:notadate")
    good = _ics_event("DTSTART:20240101T100000Z")

    assert calendar_module.summarize_calendar_parts_with_skips([broken, good]) == (
        ["Standup", "Standup (2024-01-01T10:00:00+00:00)"],
        0,
        1,
    )


def _invite_eml(ics: str) -> bytes:
    return (
        "From: alice@example.com\r\nTo: bob@example.com\r\nSubject: Standup\r\n"
        "MIME-Version: 1.0\r\n"
        'Content-Type: multipart/mixed; boundary="B"\r\n\r\n'
        "--B\r\nContent-Type: text/plain\r\n\r\nSee the invite.\r\n"
        "--B\r\nContent-Type: text/calendar; method=REQUEST; charset=utf-8\r\n\r\n"
        f"{ics}--B--\r\n"
    ).encode()


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        (("DTSTART:notadate",), "Standup"),
        (("DTSTART:2024-01-01",), "Standup"),
        (("DTSTART:20240101T100000Z", "DTEND:tomorrow"), "Standup (2024-01-01T10:00:00+00:00)"),
        # An unreadable start drops the event's dates; the end is not shown alone.
        (("DTSTART:notadate", "DTEND:20240101T110000Z"), "Standup"),
    ],
)
def test_conversion_with_unreadable_calendar_date_succeeds_and_warns(
    tmp_path, lines, expected
) -> None:
    import yaml

    from dead_letter.core import ConvertOptions, _pipeline, convert, convert_to_bundle

    source = tmp_path / "invite.eml"
    source.write_bytes(_invite_eml(_ics_event(*lines)))

    result = convert(source, output=tmp_path / "invite.md")
    bundle = convert_to_bundle(source, bundle_root=tmp_path / "cabinet", source_handling="copy")

    assert result.success, result.error
    assert bundle.success, bundle.error
    markdown = (tmp_path / "invite.md").read_text(encoding="utf-8")
    front_matter = yaml.safe_load(markdown.split("---", 2)[1])
    assert front_matter["calendar"] == [expected]

    _result, _parsed, _rendered, diagnostics = _pipeline._build_rendered_markdown(
        source, ConvertOptions()
    )
    assert diagnostics is not None
    codes = [warning["code"] for warning in diagnostics["warnings"]]
    assert codes.count("calendar_date_unreadable") == 1
    assert "calendar_summary_skipped" not in codes
    assert diagnostics["state"] == "degraded"

    _result, _parsed, rendered, diagnostics = _pipeline._build_rendered_markdown(
        source, ConvertOptions(no_calendar_summary=True)
    )
    assert "calendar" not in rendered.front_matter
    assert diagnostics is not None
    assert "calendar_date_unreadable" not in [warning["code"] for warning in diagnostics["warnings"]]


def test_repeated_valid_dtstart_is_omitted_without_unreadable_warning(tmp_path) -> None:
    # icalendar returns a repeated DTSTART as a list; that is not a failed read,
    # so it keeps the earlier behaviour: dates omitted, no warning.
    from dead_letter.core import ConvertOptions, _pipeline
    from dead_letter.core import calendar as calendar_module

    ics = _ics_event(
        "DTSTART:20240101T100000Z", "DTSTART:20240102T100000Z", "DTEND:20240101T110000Z"
    )

    assert calendar_module.summarize_calendar_parts_with_skips([ics]) == (["Standup"], 0, 0)

    source = tmp_path / "invite.eml"
    source.write_bytes(_invite_eml(ics))
    _result, _parsed, rendered, diagnostics = _pipeline._build_rendered_markdown(
        source, ConvertOptions()
    )
    assert rendered.front_matter["calendar"] == ["Standup"]
    assert diagnostics is not None
    assert "calendar_date_unreadable" not in [warning["code"] for warning in diagnostics["warnings"]]


def test_summarize_calendar_parts_uses_the_first_of_repeated_summaries() -> None:
    # RFC 5545 allows one SUMMARY per event; icalendar returns a list for more.
    ics = _ics_event("SUMMARY;LANGUAGE=fr:Revue", "DTSTART:20240101T100000Z")

    assert summarize_calendar_parts([ics]) == ["Standup (2024-01-01T10:00:00+00:00)"]


def _calendar_message(charset: str | None, transfer_encoding: str, ics: bytes) -> bytes:
    if transfer_encoding == "base64":
        body = base64.encodebytes(ics)
    elif transfer_encoding == "quoted-printable":
        body = quopri.encodestring(ics)
    else:
        body = ics
    content_type = b"Content-Type: text/calendar; method=REQUEST"
    if charset is not None:
        content_type += b"; charset=" + charset.encode("ascii")
    return (
        b"From: alice@example.com\r\nSubject: Invite\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="B"\r\n\r\n'
        b"--B\r\nContent-Type: text/plain\r\n\r\nSee the invite.\r\n"
        b"--B\r\n" + content_type + b"\r\nContent-Transfer-Encoding: "
        + transfer_encoding.encode("ascii") + b"\r\n\r\n" + body + b"\r\n--B--\r\n"
    )


def _summary_ics(summary: str, encoding: str) -> bytes:
    return (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:x\r\nBEGIN:VEVENT\r\nUID:1\r\n"
        f"SUMMARY:{summary}\r\nDTSTART:20240101T100000Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    ).encode(encoding)


@pytest.mark.parametrize(("charset", "transfer_encoding", "encoding", "summary"), [
    ("iso-8859-1", "base64", "latin-1", "Café meeting"),
    ("iso-8859-1", "quoted-printable", "latin-1", "Café meeting"),
    ("iso-8859-1", "8bit", "latin-1", "Café meeting"),
    ("windows-1252", "8bit", "cp1252", "\u201cQuarterly\u201d review"),
    ("utf-16", "base64", "utf-16", "Café meeting"),
    ("utf-8", "base64", "utf-8", "Réunion 会議"),
    (None, "8bit", "utf-8", "Réunion 会議"),
])
def test_calendar_summary_decodes_the_declared_charset(
    charset: str | None, transfer_encoding: str, encoding: str, summary: str,
) -> None:
    raw = _calendar_message(charset, transfer_encoding, _summary_ics(summary, encoding))

    parsed = parse_eml_bytes(raw, source=Path("invite.eml"))

    assert summarize_calendar_parts(parsed.calendar_parts) == [f"{summary} (2024-01-01T10:00:00+00:00)"]


@pytest.mark.parametrize("charset", ["x-unknown", "base64", "idna"])
def test_calendar_summary_falls_back_to_utf8_for_an_unusable_charset(charset: str) -> None:
    raw = _calendar_message(charset, "base64", _summary_ics("Réunion 会議", "utf-8"))

    parsed = parse_eml_bytes(raw, source=Path("invite.eml"))

    assert summarize_calendar_parts(parsed.calendar_parts) == ["Réunion 会議 (2024-01-01T10:00:00+00:00)"]


_TAGS = "\U000e0068\U000e0069"


def _event_ics(*lines: str) -> bytes:
    return "\r\n".join(["BEGIN:VCALENDAR", "BEGIN:VEVENT", *lines, "END:VEVENT", "END:VCALENDAR", ""]).encode()


def _calendar_front_matter(tmp_path: Path, ics: bytes, *, strip: bool = True) -> tuple[list[str], dict]:
    source = tmp_path / "invite.eml"
    source.write_bytes(_calendar_message("utf-8", "base64", ics))
    result, diagnostics = convert_to_bundle_with_diagnostics(
        source, bundle_root=tmp_path / "out", source_handling="copy",
        options=ConvertOptions(strip_hidden_text=strip),
    )
    assert result.success and result.markdown is not None and diagnostics is not None
    front = yaml.safe_load(result.markdown.read_text(encoding="utf-8").split("---\n", 2)[1])
    return front["calendar"], diagnostics.get("stripped_hidden_text", {})


# A run of characters removed for one reason counts once, as in other headers.
@pytest.mark.parametrize(("lines", "removed"), [
    ((f"SUMMARY:Meet{_TAGS}ing", "DTSTART:20240101T100000Z"), 1),
    (("SUMMARY:Meet\u00ad\u200bing", "DTSTART:20240101T100000Z"), 1),
    (("SUMMARY:\u202eMeeting\u2069", "DTSTART:20240101T100000Z"), 2),
    ((f"SUMMARY;LANGUAGE=en:Meet\r\n {_TAGS}\r\n ing", "DTSTART:20240101T100000Z"), 1),
    (("SUMMARY:Meeting", f"DTSTART:2024{_TAGS}0101T100000Z"), 1),
    ((f"SUMMARY :Meet{_TAGS}ing", f"DTSTART :2024{_TAGS}0101T100000Z"), 2),
    ((f"SUM{_TAGS}MARY:Meeting", f"DT\u200bSTART:20240101T100000Z{_TAGS}"), 3),
    (("SUMMARY:Meeting", "DTSTART:20240101T100000Z", f"DESCRIPTION:x{_TAGS}"), 0),
])
def test_calendar_line_without_its_invisible_characters(
    tmp_path: Path, lines: tuple[str, ...], removed: int,
) -> None:
    calendar, stripped = _calendar_front_matter(tmp_path, _event_ics(*lines))
    assert calendar == ["Meeting (2024-01-01T10:00:00+00:00)"]
    assert stripped.get("count", 0) == removed


def test_summary_of_only_invisible_characters_is_an_empty_summary(tmp_path: Path) -> None:
    invisible, _ = _calendar_front_matter(tmp_path, _event_ics(f"SUMMARY:{_TAGS}\u200b", "DTSTART:20240101T100000Z"))
    empty, _ = _calendar_front_matter(tmp_path, _event_ics("SUMMARY:", "DTSTART:20240101T100000Z"))
    assert invisible == empty == ["(no summary) (2024-01-01T10:00:00+00:00)"]


def test_calendar_line_keeps_invisible_characters_without_the_option(tmp_path: Path) -> None:
    ics = _event_ics(f"SUMMARY:Meet{_TAGS}ing", "DTSTART:20240101T100000Z")
    calendar, stripped = _calendar_front_matter(tmp_path, ics, strip=False)
    assert calendar == [f"Meet{_TAGS}ing (2024-01-01T10:00:00+00:00)"]
    assert stripped == {}


def test_calendar_line_in_directory_and_mbox_conversion(tmp_path: Path) -> None:
    raw = _calendar_message("utf-8", "base64", _event_ics(f"SUMMARY:Meet{_TAGS}ing", "DTSTART:20240101T100000Z"))
    source = tmp_path / "in"
    source.mkdir()
    (source / "invite.eml").write_bytes(raw)
    archive = tmp_path / "mail.mbox"
    archive.write_bytes(b"From a@example.com Mon Jan  1 10:00:00 2024\r\n" + raw + b"\r\n")
    results = [*convert_dir(source, output=tmp_path / "out"), *convert_mbox(archive, output=tmp_path / "mbox")]
    assert len(results) == 2
    for result in results:
        assert result.output is not None
        front = yaml.safe_load(result.output.read_text(encoding="utf-8").split("---\n", 2)[1])
        assert front["calendar"] == ["Meeting (2024-01-01T10:00:00+00:00)"]


def test_calendar_event_bomb_capped() -> None:
    from dead_letter.core import calendar as calendar_module

    def _many_events(count: int) -> str:
        events = "".join(
            f"BEGIN:VEVENT\r\nUID:{i}\r\nSUMMARY:Event {i}\r\nEND:VEVENT\r\n"
            for i in range(count)
        )
        return f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\n{events}END:VCALENDAR\r\n"

    cap = calendar_module.MAX_CALENDAR_EVENTS
    assert cap == 250
    exact = summarize_calendar_parts([_many_events(cap)])
    assert len(exact) == cap
    assert exact[0] == "Event 0" and exact[-1] == f"Event {cap - 1}"

    bomb = summarize_calendar_parts([_many_events(500)])
    assert len(bomb) == cap
    assert bomb[-1] == f"Event {cap - 1}"


def test_calendar_huge_summary_truncated() -> None:
    from dead_letter.core import calendar as calendar_module

    cap = calendar_module.MAX_CALENDAR_SUMMARY_CHARS
    assert cap == 500
    ics = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:1\r\n"
        f"SUMMARY:{'X' * 2000}\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    summaries = summarize_calendar_parts([ics])
    assert summaries == ["X" * cap]
