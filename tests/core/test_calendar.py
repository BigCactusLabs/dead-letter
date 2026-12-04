from __future__ import annotations

from dead_letter.core.calendar import summarize_calendar_parts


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
