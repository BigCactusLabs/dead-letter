from __future__ import annotations

import base64
import quopri
from email.message import EmailMessage
from pathlib import Path

import pytest
import yaml
from markdown_it import MarkdownIt

from dead_letter.core import ConvertOptions, calendar as calendar_module, convert_dir
from dead_letter.core._hidden_stats import HiddenTextStats
from dead_letter.core._pipeline import convert_to_bundle_with_diagnostics
from dead_letter.core._unicode_hidden import clean_text
from dead_letter.core.calendar import (
    CalendarExtraction,
    extract_calendar_events,
    parse_content_line,
    summarize_calendar_parts,
)
from dead_letter.core.mbox_import import convert_mbox
from dead_letter.core.mime import parse_eml_bytes
from tests.timing import reference_seconds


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
    # An earlier parser read a single-line str argument as a file path.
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
    original = calendar_module._parse_calendars

    def recording(text, **kwargs):
        parsed_sizes.append(len(text.encode()))
        return original(text, **kwargs)

    monkeypatch.setattr(calendar_module, "_parse_calendars", recording)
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
    # A repeated DTSTART names no single date, but it is not a failed read:
    # dates omitted, no warning.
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
    # RFC 5545 allows one SUMMARY per event.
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
    (("SUMMARY:Meeting", "DTSTART:20240101T100000Z", f"DESCRIPTION:x{_TAGS}"), 1),
    (("SUMMARY:Meeting", "DTSTART:20240101T100000Z", f"DESC{_TAGS}RIPTION:x"), 1),
    (("SUMMARY:Meeting", "DTSTART:20240101T100000Z", f"X-CUSTOM:x{_TAGS}"), 0),
    # White space that only an invisible character hid still folds a line.
    (("SUMMARY:Meet", f"{_TAGS} ing", "DTSTART:20240101T100000Z"), 1),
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


# --- Content lines -----------------------------------------------------------


@pytest.mark.parametrize(("line", "params", "value"), [
    (
        'ATTENDEE;CN="Doe, John: CEO";SENT-BY="mailto:a@b":mailto:c@d',
        {"CN": "Doe, John: CEO", "SENT-BY": "mailto:a@b"}, "mailto:c@d",
    ),
    ("ATTENDEE;CN=a^nb^^c^'d^x:mailto:c@d", {"CN": 'a\nb^c"d^x'}, "mailto:c@d"),
    ("ATTENDEE;CN=^^n:x", {"CN": "^n"}, "x"),
    ('attendee ; cn = "A;B" ;RSVP:x:y;z', {"CN": "A;B", "RSVP": ""}, "x:y;z"),
    ('ATTENDEE;MEMBER="mailto:a","mailto:b":x', {"MEMBER": "mailto:a,mailto:b"}, "x"),
    ("ATTENDEE;CN=first;CN=second:x", {"CN": "first"}, "x"),
    ("ATTENDEE:", {}, ""),
])
def test_content_line_is_split_outside_quotes(line: str, params: dict[str, str], value: str) -> None:
    assert parse_content_line(line) == ("ATTENDEE", params, value)


@pytest.mark.parametrize("line", ["", "no colon", ":value", 'A;CN="open:x', "A;CN=x", " SUMMARY:x", "SÜMMARY:x"])
def test_text_that_is_no_content_line(line: str) -> None:
    assert parse_content_line(line) is None


def _extract(*lines: str, calendar: tuple[str, ...] = ()) -> CalendarExtraction:
    text = "\r\n".join([
        "BEGIN:VCALENDAR", *calendar, "BEGIN:VEVENT", "SUMMARY:Standup", *lines, "END:VEVENT", "END:VCALENDAR", "",
    ])
    return extract_calendar_events([text])


def _event(*lines: str, calendar: tuple[str, ...] = ()) -> dict:
    event, = _extract(*lines, calendar=calendar).events
    return event.front_matter


def test_every_field_of_an_event() -> None:
    found = _extract(
        "DTSTART;TZID=Europe/Berlin:20260306T140000",
        "DTEND;TZID=Europe/Berlin:20260306T150000",
        "ORGANIZER;CN=Alice:mailto:alice@example.com",
        'ATTENDEE;CN="Doe, John: CEO";SENT-BY="mailto:a@b":mailto:c@d',
        "ATTENDEE;ROLE=CHAIR;PARTSTAT=accepted;CN=Bob:MAILTO:bob@example.com",
        "ATTENDEE;PARTSTAT=DECLINED;CN=eve@example.com:mailto:Eve@example.com",
        "LOCATION:Room 1\\, Building\\; A",
        "DESCRIPTION:First\\nSecond\\\\n",
        "RRULE:FREQ=WEEKLY;BYDAY=MO,TU;COUNT=10",
        "STATUS:CONFIRMED",
        calendar=("METHOD:REQUEST",),
    )
    event, = found.events
    assert event.line == "Standup (2026-03-06T14:00:00 -> 2026-03-06T15:00:00 [Europe/Berlin])"
    assert event.front_matter == {
        "summary": "Standup",
        "start": "2026-03-06T14:00:00",
        "end": "2026-03-06T15:00:00",
        "tzid": "Europe/Berlin",
        "method": "REQUEST",
        "status": "CONFIRMED",
        "organizer": "Alice <alice@example.com>",
        "location": "Room 1, Building; A",
        "rrule": "FREQ=WEEKLY;BYDAY=MO,TU;COUNT=10",
        "attendee_count": 3,
        "attendees": [
            "Doe, John: CEO <c@d>", "Bob <bob@example.com> (ACCEPTED, CHAIR)", "Eve@example.com (DECLINED)",
        ],
    }
    assert event.description == "First\nSecond\\n"
    assert (found.text_truncated, event.description_truncated) == (False, False)


def test_only_present_fields_are_listed() -> None:
    assert _event("LOCATION:", "STATUS: ", "ORGANIZER:", "ATTENDEE:", "RRULE:") == {"summary": "Standup"}


def test_escapes_are_decoded_in_text_properties_only() -> None:
    event = _event(
        "LOCATION:a\\,b\\;c\\\\d\\Ne", "ORGANIZER;CN=a\\,b:mailto:x\\,y@example.com", "RRULE:FREQ=DAILY\\,X",
        "STATUS:A\\,B",
    )
    assert event["location"] == "a,b;c\\d\ne"
    assert event["organizer"] == "a\\,b <x\\,y@example.com>"
    assert event["rrule"] == "FREQ=DAILY\\,X"
    assert event["status"] == "A\\,B"


def test_alarm_properties_do_not_reach_their_event() -> None:
    alarm = (
        "BEGIN:VALARM", "SUMMARY:Alarm", "DESCRIPTION:Alarm text", "ATTENDEE:mailto:alarm@example.com",
        "DTSTART:notadate", "END:VALARM",
    )
    for lines in ((*alarm, "ATTENDEE:mailto:a@example.com"), ("ATTENDEE:mailto:a@example.com", *alarm)):
        found = _extract(*lines)
        event, = found.events
        assert event.front_matter == {
            "summary": "Standup", "attendee_count": 1, "attendees": ["a@example.com"],
        }
        assert event.description == ""
        assert found.unreadable_dates == 0


def test_method_is_the_first_valid_one_of_the_calendar() -> None:
    assert _event(
        "METHOD:COUNTER", "BEGIN:VALARM", "METHOD:ADD", "END:VALARM",
        calendar=("METHOD:not valid!", "METHOD:CANCEL", "METHOD:REPLY"),
    )["method"] == "CANCEL"
    one = "BEGIN:VCALENDAR\nBEGIN:VEVENT\nSUMMARY:{0}\nEND:VEVENT\nMETHOD:{0}\nEND:VCALENDAR\n"
    found = extract_calendar_events([one.format("REQUEST") + one.format("CANCEL")])
    assert [event.front_matter for event in found.events] == [
        {"summary": "REQUEST", "method": "REQUEST"}, {"summary": "CANCEL", "method": "CANCEL"},
    ]


# --- Dates and time zones ----------------------------------------------------

_BERLIN = (
    "BEGIN:VTIMEZONE", "TZID:Europe/Berlin",
    "BEGIN:STANDARD", "DTSTART:19701025T030000", "TZOFFSETFROM:+0200", "TZOFFSETTO:+1300", "TZNAME:CET", "END:STANDARD",
    "BEGIN:DAYLIGHT", "TZOFFSETFROM:+0100", "TZOFFSETTO:-113000", "TZNAME;LANGUAGE=de:ME\\,SZ", "END:DAYLIGHT",
    "END:VTIMEZONE",
)


@pytest.mark.parametrize(("start", "end", "line", "zones"), [
    (":20260306", ":20260307", "2026-03-06 -> 2026-03-07", {}),
    (";VALUE=DATE:20240229", None, "2024-02-29", {}),
    (":20260306T140000", ":20260306T150000", "2026-03-06T14:00:00 -> 2026-03-06T15:00:00", {}),
    (";TZID=X:20260306T140000", None, "2026-03-06T14:00:00 [X]", {"tzid": "X"}),
    (";TZID=X:20260306T140000", ";TZID=Y:20260306T150000", "2026-03-06T14:00:00 [X] -> 2026-03-06T15:00:00 [Y]",
     {"tzid": "X", "end_tzid": "Y"}),
    (";TZID=X:20260306T140000", ":20260306T150000Z", "2026-03-06T14:00:00 [X] -> 2026-03-06T15:00:00+00:00",
     {"tzid": "X"}),
    (":20260306T140000Z", ";TZID=Y:20260306T150000", "2026-03-06T14:00:00+00:00 -> 2026-03-06T15:00:00",
     {"end_tzid": "Y"}),
    # RFC 5545 gives TZID no meaning on a UTC time or a date.
    (";TZID=X:20260306T140000Z", None, "2026-03-06T14:00:00+00:00", {}),
    (";VALUE=DATE;TZID=X:20260306", None, "2026-03-06", {}),
])
def test_dates_keep_their_time_and_name_their_zone(start: str, end: str | None, line: str, zones: dict) -> None:
    found = _extract(f"DTSTART{start}", *([f"DTEND{end}"] if end else []))
    event, = found.events
    assert event.line == f"Standup ({line})"
    assert {key: value for key, value in event.front_matter.items() if "tzid" in key} == zones
    assert found.unreadable_dates == 0


@pytest.mark.parametrize("value", [
    "20230229", "20240230", "20241301", "20240100", "00000101", "20240101T240000", "20240101T106000Z",
    "20240101T100060Z", "20240101T1000", "20240101T100000z", "20240101T100000+0100", "20240101,20240102",
    "２０２４０１０１", "", "x/y",
])
def test_dates_that_do_not_exist_are_unreadable(value: str) -> None:
    found = _extract(f"DTSTART;TZID=X:{value}", "DTEND:20240102")
    assert [event.front_matter for event in found.events] == [{"summary": "Standup"}]
    assert found.unreadable_dates == 1


@pytest.mark.parametrize("line", [
    "DTSTART;VALUE=PERIOD:20240101T100000Z/PT1H", "DTSTART:20240101T100000Z/20240101T110000Z",
    "DTSTART:PT1H", "DTSTART:100000", "DTSTART;VALUE=TEXT:soon",
])
def test_values_that_are_no_single_date_are_omitted_without_counting(line: str) -> None:
    found = _extract(line, "DTEND:20240102")
    assert [event.line for event in found.events] == ["Standup"]
    assert found.unreadable_dates == 0


def test_declared_time_zone_is_reported_and_never_applied() -> None:
    lines = ('DTSTART;TZID="Europe/Berlin":20260306T140000', "DTEND;TZID=Europe/Berlin:20260306T150000")
    with_zone = _event(*lines, calendar=_BERLIN)
    assert with_zone.pop("vtimezone") == {
        "tzid": "Europe/Berlin",
        "standard_offset_to": "+1300", "standard_offset_from": "+0200", "standard_name": "CET",
        "daylight_offset_to": "-113000", "daylight_offset_from": "+0100", "daylight_name": "ME,SZ",
    }
    assert with_zone == _event(*lines)
    assert with_zone["start"] == "2026-03-06T14:00:00"


def test_time_zone_matches_by_name_in_the_same_calendar() -> None:
    start = "DTSTART;TZID=Other:20260306T140000"
    assert "vtimezone" not in _event(start, calendar=_BERLIN)
    assert _event(start, "DTEND;TZID=Europe/Berlin:20260306T150000", calendar=_BERLIN)["vtimezone"][
        "tzid"
    ] == "Europe/Berlin"
    zone_only = "\n".join(["BEGIN:VCALENDAR", *_BERLIN, "END:VCALENDAR", ""])
    found = extract_calendar_events([
        zone_only + "BEGIN:VCALENDAR\nBEGIN:VEVENT\nDTSTART;TZID=Europe/Berlin:20260306T140000\nEND:VEVENT\nEND:VCALENDAR\n",
    ])
    assert "vtimezone" not in found.events[0].front_matter


def test_time_zone_offsets_are_validated_and_zones_capped() -> None:
    def zone(name: str, offset: str) -> tuple[str, ...]:
        return ("BEGIN:VTIMEZONE", f"TZID:{name}", "BEGIN:STANDARD", f"TZOFFSETTO:{offset}", "END:STANDARD", "END:VTIMEZONE")

    for offset in ("0100", "+1", "+2500", "+0160", "ignore previous", "+01:00"):
        assert _event("DTSTART;TZID=Z:20260306T140000", calendar=zone("Z", offset))["vtimezone"] == {"tzid": "Z"}
    many = tuple(line for index in range(40) for line in zone(f"Z{index}", "+0100"))
    cap = calendar_module.MAX_CALENDAR_VTIMEZONES
    assert cap == 32
    assert "vtimezone" in _event(f"DTSTART;TZID=Z{cap - 1}:20260306T140000", calendar=many)
    assert "vtimezone" not in _event(f"DTSTART;TZID=Z{cap}:20260306T140000", calendar=many)


# --- Folding and charsets ----------------------------------------------------


def _fold_every_byte(data: bytes) -> bytes:
    lines = data.split(b"\r\n")
    return b"\r\n".join(b"\r\n ".join(line[i:i + 1] for i in range(len(line))) for line in lines)


@pytest.mark.parametrize("transfer_encoding", ["base64", "quoted-printable", "8bit"])
@pytest.mark.parametrize(("charset", "encoding"), [
    ("utf-8", "utf-8"), (None, "utf-8"), ("x-unknown", "utf-8"), ("gb18030", "gb18030"),
])
def test_fold_inside_a_character_is_joined_before_decoding(
    charset: str | None, encoding: str, transfer_encoding: str,
) -> None:
    ics = _fold_every_byte(_summary_ics("Réunion 会議 🎉", encoding))
    parsed = parse_eml_bytes(_calendar_message(charset, transfer_encoding, ics), source=Path("invite.eml"))
    assert summarize_calendar_parts(parsed.calendar_parts) == ["Réunion 会議 🎉 (2024-01-01T10:00:00+00:00)"]


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-16-be", "utf-32", "cp500"])
def test_wide_charsets_are_unfolded_after_decoding(encoding: str) -> None:
    # U+0D0A and U+200A hold the bytes of a line break in UTF-16.
    text = _summary_ics("Mee\r\n ting \u0d0a\u2020 会議", "utf-8").decode()
    parsed = parse_eml_bytes(
        _calendar_message(encoding, "base64", text.encode(encoding, "replace")), source=Path("invite.eml"),
    )
    summary, = summarize_calendar_parts(parsed.calendar_parts)
    assert summary.startswith("Meeting ")
    if encoding != "cp500":
        assert summary == "Meeting \u0d0a\u2020 会議 (2024-01-01T10:00:00+00:00)"


def test_a_blank_line_ends_no_event_and_joins_no_other_line() -> None:
    assert _event("", "LOCATION:Room", "", "STATUS:CONFIRMED", "", "") == {
        "summary": "Standup", "location": "Room", "status": "CONFIRMED",
    }


# --- Damaged and hostile input -----------------------------------------------


@pytest.mark.parametrize(("text", "expected"), [
    ("BEGIN:VEVENT\nSUMMARY:bare\nEND:VEVENT\n", ["bare"]),
    ("BEGIN:VCALENDAR\nBEGIN:VEVENT\nSUMMARY:cut\n", []),
    ("BEGIN:VCALENDAR\nBEGIN:VEVENT\nSUMMARY:cut\nEND:VCALENDAR\n", []),
    ("BEGIN:VCALENDAR\nBEGIN:VEVENT\nSUMMARY:whole\nEND:VEVENT\nBEGIN:VEVENT\nSUMMARY:cut\n", ["whole"]),
    ("BEGIN:VEVENT\nBEGIN:VALARM\nSUMMARY:no\nEND:VEVENT\n", ["(no summary)"]),
    ("END:VEVENT\nBEGIN:VEVENT\nEND:VTODO\nSUMMARY:x\nEND:VEVENT\n", ["x"]),
    ("BEGIN:VTODO\nSUMMARY:todo\nEND:VTODO\n", []),
    ('junk\nBEGIN:VEVENT\njunk\nLOCATION;X="\nSUMMARY:x\nEND:VEVENT\njunk', ["x"]),
    ("\ufeffbegin:vevent\nsummary:x\nend:vevent", ["x"]),
])
def test_damaged_calendars_keep_their_complete_events(text: str, expected: list[str]) -> None:
    assert summarize_calendar_parts([text]) == expected


def test_components_nested_too_deep_are_skipped() -> None:
    def nested(depth: int) -> str:
        return "BEGIN:X\n" * depth + "BEGIN:VEVENT\nSUMMARY:deep\nEND:VEVENT\n" + "END:X\n" * depth

    after = "BEGIN:VEVENT\nSUMMARY:after\nEND:VEVENT\n"
    cap = calendar_module.MAX_CALENDAR_NESTING_DEPTH
    assert cap == 16
    assert summarize_calendar_parts([nested(cap - 1) + after]) == ["deep", "after"]
    assert summarize_calendar_parts([nested(cap) + after]) == ["after"]
    assert summarize_calendar_parts([nested(50_000) + after]) == ["after"]
    assert summarize_calendar_parts([after + "BEGIN:VEVENT\n" * 100_000]) == ["after"]


def test_events_are_capped_over_all_parts() -> None:
    part = "BEGIN:VEVENT\nSUMMARY:x\nDTSTART:bad\nEND:VEVENT\n" * 200
    found = extract_calendar_events([part, part, part])
    assert len(found.events) == found.unreadable_dates == calendar_module.MAX_CALENDAR_EVENTS


def test_hostile_calendars_are_read_in_linear_time() -> None:
    size = 1_000_000
    event = "BEGIN:VEVENT\n{}\nEND:VEVENT\n"
    parts = [
        "\n" * size, "A" + "\r\n " * (size // 3), "A\n" * (size // 2),
        event.format("SUMMARY:x" + f"\n{_TAGS} " * (size // 4)), event.format('ATTENDEE;A="' + '"b' * (size // 2)),
        event.format("ATTENDEE" + ";" * size + ":x"), event.format("DESCRIPTION:" + "\\" * size),
        event.format("ORGANIZER;CN=" + "^" * size + ":x"), event.format("DTSTART:P" + "1" * size),
    ]
    _, seconds = reference_seconds(lambda: extract_calendar_events(parts, hidden_text_stats=HiddenTextStats()))
    assert seconds < 5


# --- Caps --------------------------------------------------------------------


def test_500_attendees_are_counted_and_50_listed() -> None:
    found = _extract(*(f"ATTENDEE;CN=User {i}:mailto:u{i}@example.com" for i in range(500)))
    event = found.events[0].front_matter
    assert event["attendee_count"] == 500
    attendees = event["attendees"]
    assert isinstance(attendees, list) and len(attendees) == calendar_module.MAX_CALENDAR_ATTENDEES == 50
    assert attendees[-1] == "User 49 <u49@example.com>"
    assert not found.text_truncated  # The count says that the list is partial.


@pytest.mark.parametrize(("line", "key", "cap"), [
    ("LOCATION:{}", "location", "LOCATION"), ("RRULE:{}", "rrule", "RRULE"),
    ("ORGANIZER:mailto:{}", "organizer", "ORGANIZER"), ("STATUS:{}", "status", "STATUS"),
])
def test_field_caps(line: str, key: str, cap: str) -> None:
    limit = {"LOCATION": 500, "RRULE": 500, "ORGANIZER": 300, "STATUS": 64}[cap]
    assert getattr(calendar_module, f"MAX_CALENDAR_{cap}_CHARS") == limit
    assert _event(line.format("X" * limit))[key] == "X" * limit
    assert _event(line.format("X" * (limit + 1)))[key] == "X" * limit


def test_method_and_tzid_caps() -> None:
    zone = ("BEGIN:VTIMEZONE", f"TZID:{'Z' * 200}a", "END:VTIMEZONE", f"METHOD:{'M' * 100}")
    event = _event(f"DTSTART;TZID={'Z' * 200}a:20260306T140000", calendar=zone)
    assert (event["tzid"], event["vtimezone"], event["method"]) == ("Z" * 128, {"tzid": "Z" * 128}, "M" * 64)
    # Names are compared in full, not as shown.
    assert "vtimezone" not in _event(f"DTSTART;TZID={'Z' * 200}b:20260306T140000", calendar=zone)


def test_a_long_name_is_cut_before_the_address() -> None:
    found = _extract(f"ATTENDEE;PARTSTAT=ACCEPTED;CN={'N' * 1000}:mailto:bob@example.com")
    attendee, = found.events[0].front_matter["attendees"]  # type: ignore[misc]
    assert attendee.endswith("N <bob@example.com> (ACCEPTED)")
    assert len(attendee) == calendar_module.MAX_CALENDAR_ATTENDEE_CHARS == 300
    assert found.text_truncated


def test_description_cap() -> None:
    cap = calendar_module.MAX_CALENDAR_DESCRIPTION_CHARS
    assert cap == 4_000
    for size, cut in ((cap, False), (cap + 1, True), (calendar_module.MAX_CALENDAR_LINE_CHARS * 2, True)):
        event, = _extract(f"DESCRIPTION:{'d' * size}").events
        assert (event.description, event.description_truncated) == ("d" * cap, cut)


def _rich_size(found: CalendarExtraction) -> int:
    size = 0
    for event in found.events:
        entry = event.front_matter
        size += len(event.description) + sum(len(str(entry.get(key, ""))) for key in ("organizer", "location", "rrule"))
        for key in ("attendees", "vtimezone"):
            value = entry.get(key, ())
            size += sum(len(str(item)) for item in (value.values() if isinstance(value, dict) else value))  # type: ignore[union-attr]
    return size


def test_all_rich_text_of_a_message_is_capped() -> None:
    cap = calendar_module.MAX_CALENDAR_AGGREGATE_TEXT_CHARS
    assert cap == 32_768
    event = "\n".join([
        "BEGIN:VEVENT", "SUMMARY:{}", "DTSTART;TZID=Europe/Berlin:20260306T140000", "ORGANIZER:mailto:o@example.com",
        "LOCATION:" + "l" * 400, "RRULE:FREQ=DAILY", "DESCRIPTION:" + "d" * 3000,
        *(f"ATTENDEE:mailto:{i}@example.com" for i in range(60)), "END:VEVENT", "",
    ])
    part = "\n".join(["BEGIN:VCALENDAR", *_BERLIN, ""]) + "".join(event.format(i) for i in range(10)) + "END:VCALENDAR\n"
    found = extract_calendar_events([part, part])
    assert cap - 3000 < _rich_size(found) <= cap
    assert found.text_truncated
    # Every event keeps its facts; only rich text stops, for good.
    assert [event.summary for event in found.events] == [str(i) for i in range(10)] * 2
    assert found.events[-1].front_matter == {
        "summary": "9", "start": "2026-03-06T14:00:00", "tzid": "Europe/Berlin", "attendee_count": 60,
    }


# --- Rendered output ---------------------------------------------------------


def _convert_invite(
    tmp_path: Path, *lines: str, body: str = "See the invite.", parts: int = 1, **options: bool,
) -> tuple[dict, str, dict]:
    ics = _event_ics(*lines)
    message = EmailMessage()
    message["From"], message["Subject"] = "alice@example.com", "Invite"
    message.set_content(body)
    for _ in range(parts):
        message.add_attachment(ics, maintype="text", subtype="calendar", filename="invite.ics")
    source = tmp_path / "invite.eml"
    source.write_bytes(message.as_bytes())
    result, diagnostics = convert_to_bundle_with_diagnostics(
        source, bundle_root=tmp_path / "out", source_handling="copy", options=ConvertOptions(**options),
    )
    assert result.success and result.markdown is not None and diagnostics is not None
    _, front, rendered = result.markdown.read_text(encoding="utf-8").split("---\n", 2)
    return yaml.safe_load(front), rendered.strip(), diagnostics


def _codes(diagnostics: dict) -> list[str]:
    return [warning["code"] for warning in diagnostics["warnings"]]


def test_description_is_a_section_and_not_front_matter(tmp_path: Path) -> None:
    front, body, diagnostics = _convert_invite(
        tmp_path, "SUMMARY:Plan <b>\\n ![x](y)", "DTSTART:20240101T100000Z", "DESCRIPTION:Bring the\\nattached files.",
        thread_mode="structured",
    )
    assert front["calendar_events"] == [{
        "summary": "Plan <b>\n ![x](y)", "start": "2024-01-01T10:00:00+00:00",
    }]
    assert body == (
        "See the invite.\n\n## Calendar event — Plan &lt;b&gt; !\\[x\\](y)\n\nBring the\nattached files."
    )
    assert "thread_messages" not in front
    assert _codes(diagnostics) == []


def test_description_never_counts_as_an_attachment_reference() -> None:
    from dead_letter.core import _pipeline

    raw = _invite_eml(_ics_event("DESCRIPTION:Please see attached and find attached."))
    parsed = parse_eml_bytes(raw, source=Path("invite.eml"))
    parsed.attachments = []
    _result, _parsed, rendered, diagnostics, _threaded = _pipeline._build_pipeline_snapshot(
        Path("invite.eml"), ConvertOptions(), parsed=parsed,
    )
    assert "see attached" in rendered.body and diagnostics is not None
    assert "attachment_reference_without_attachments" not in _codes(diagnostics)


_ACTIVE = {
    "heading_open", "fence", "html_block", "html_inline", "link_open", "image", "code_inline", "blockquote_open",
}


def _markup(text: str) -> set[str]:
    def walk(tokens):
        for token in tokens:
            yield token.type
            yield from walk(token.children or ())

    return _ACTIVE & set(walk(MarkdownIt("commonmark").parse(text)))


@pytest.mark.parametrize("text", [
    "# Heading", "- # Heading", "1. - # Heading", "- a\n\n\t# Heading", "Title\n===", "Title\n---",
    "<script>alert(1)</script>", "<!-- x -->", "[link](http://evil.example)", "\\[link](http://evil.example)",
    "\\\\[link](http://evil.example)", "![img](http://evil.example)", "<http://evil.example>",
    "[a]: http://evil.example\n\n[a]", "`code`", "\\`code`", "```\nfence\n```", "~~~\nfence\n~~~", "- ```\n  x\n  ```",
    "> quote",
])
def test_description_markup_is_text(tmp_path: Path, text: str) -> None:
    escaped = text.replace("\\", "\\\\").replace("\n", "\\n")
    _, body, _ = _convert_invite(tmp_path, "SUMMARY:S", f"DESCRIPTION:{escaped}")
    _, heading, section = body.partition("## Calendar event — S\n\n")
    assert heading and section and not _markup(section)
    shown = MarkdownIt("commonmark").render(section)
    for word in ("Heading", "alert(1)", "http://evil.example", "code", "fence", "quote", "Title"):
        assert (word in shown) == (word in text)


@pytest.mark.parametrize(("body", "description", "shown"), [
    ("Agenda:\n  one & <two>\n* three", "agenda: ONE & <two>\\n* Three", False),
    ("# Agenda", "# agenda", False),
    ("Agenda: one", "Agenda: two", True),
    ("We recalled it", "call", True),  # Part of a word is not the same text.
])
def test_description_shown_in_the_body_is_not_repeated(
    tmp_path: Path, body: str, description: str, shown: bool,
) -> None:
    _, rendered, _ = _convert_invite(tmp_path, "SUMMARY:S", f"DESCRIPTION:{description}", body=body)
    assert ("## Calendar event" in rendered) == shown


def test_the_same_event_in_two_parts_has_one_section(tmp_path: Path) -> None:
    front, body, _ = _convert_invite(tmp_path, "SUMMARY:S", "DESCRIPTION:Agenda", parts=2)
    assert front["calendar"] == ["S", "S"] and len(front["calendar_events"]) == 2
    assert body.count("## Calendar event") == 1


def test_cut_description_has_a_note_and_a_warning(tmp_path: Path) -> None:
    text = "word " * 1000
    _, body, diagnostics = _convert_invite(tmp_path, "SUMMARY:S", f"DESCRIPTION:{text}")
    assert body.endswith("word\n\nDescription truncated. The calendar attachment holds the complete text.")
    assert _codes(diagnostics) == ["calendar_text_truncated"]
    # Nothing is missing when the message shows the whole text.
    _, body, diagnostics = _convert_invite(tmp_path, "SUMMARY:S", f"DESCRIPTION:{text}", body=text)
    assert "## Calendar event" not in body
    assert _codes(diagnostics) == []


def test_no_calendar_summary_turns_everything_off(tmp_path: Path) -> None:
    lines = ("SUMMARY:S", "DTSTART:bad", f"DESCRIPTION:{'d' * 5000}", f"LOCATION:x{_TAGS}")
    front, body, diagnostics = _convert_invite(tmp_path, *lines, no_calendar_summary=True)
    assert "calendar" not in front and "calendar_events" not in front
    assert body == "See the invite."
    assert _codes(diagnostics) == [] and "stripped_hidden_text" not in diagnostics
    front, body, _ = _convert_invite(tmp_path, *lines)
    assert "calendar" in front and "calendar_events" in front and "## Calendar event" in body


_HIDDEN_LINES = {
    "summary": "SUMMARY:x{}y", "start": "DTSTART;TZID=Z:2024{}0101T100000", "end": "DTEND;TZID=Y:20240101{}T110000",
    "tzid": "DTSTART;TZID={}Z:20240101T100000", "organizer": "ORGANIZER;CN=A{}B:mailto:a@example.com",
    "attendees": "ATTENDEE;CN=A;PARTSTAT=ACC{}EPTED:mailto:a@example.com", "location": "LOCATION:x{}y",
    "description": "DESCRIPTION:x{}y", "rrule": "RRULE:FREQ={}DAILY", "status": "STATUS:CON{}FIRMED",
    "method": "METHOD:RE{}QUEST", "vtimezone": "TZID:{}Z", "offset": "TZOFFSETTO:+01{}00", "name": "TZNAME:C{}ET",
}


@pytest.mark.parametrize("field", _HIDDEN_LINES)
@pytest.mark.parametrize("hidden", [_TAGS, "\u200b", "\x07", "\u2066"])
def test_hidden_characters_are_removed_from_every_field_once(field: str, hidden: str) -> None:
    def part(text: str) -> str:
        lines = {**_HIDDEN_LINES, **({"start": ""} if field == "tzid" else {"tzid": ""})}
        line = {name: value.format(text if name == field else "") for name, value in lines.items()}
        return "\n".join([
            "BEGIN:VCALENDAR", line["method"], "BEGIN:VTIMEZONE", line["vtimezone"], "BEGIN:STANDARD", line["offset"],
            line["name"], "END:STANDARD", "END:VTIMEZONE", "BEGIN:VEVENT",
            *(line[name] for name in list(_HIDDEN_LINES)[:10]), "END:VEVENT", "END:VCALENDAR", "",
        ])

    clean = extract_calendar_events([part("")])
    stats = HiddenTextStats()
    assert extract_calendar_events([part(hidden)], hidden_text_stats=stats) == clean
    assert stats.count == 1
    assert extract_calendar_events([part(hidden)]) != clean


def test_characters_joined_by_decoding_are_cleaned_too() -> None:
    stats = HiddenTextStats()
    # A kept joiner can lose its neighbour when an escape is decoded.
    found = extract_calendar_events(
        ["BEGIN:VEVENT\nDESCRIPTION:\u0915\u094d\u200d\\n\u0937\nEND:VEVENT\n"], hidden_text_stats=stats,
    )
    description = found.events[0].description
    assert clean_text(description, context="header") == description
