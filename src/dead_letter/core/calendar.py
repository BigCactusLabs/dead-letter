"""Calendar extraction and summarization utilities."""

from __future__ import annotations

from datetime import date, datetime

from icalendar import Calendar


def _to_iso(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()

    try:
        dt = getattr(value, "dt", None)
    except ValueError:
        # icalendar 7 keeps an unparseable date as a broken property, and
        # reading .dt from it raises BrokenCalendarProperty (a ValueError).
        return None
    if isinstance(dt, datetime):
        return dt.isoformat()
    if isinstance(dt, date):
        return dt.isoformat()
    return None


# Calendar parts are untrusted mail. icalendar parses in Python, so a part over
# this many decoded bytes is not summarized (it stays listed as an attachment).
MAX_CALENDAR_PARSE_BYTES = 2 * 1024 * 1024


def summarize_calendar_parts(parts: list[str]) -> list[str]:
    """Return compact human-readable summaries for VEVENT items."""
    return summarize_calendar_parts_within_cap(parts)[0]


def summarize_calendar_parts_within_cap(parts: list[str]) -> tuple[list[str], int]:
    """Summarize VEVENT items; also count parts skipped by the byte cap."""
    summaries, oversized, _unreadable_dates = summarize_calendar_parts_with_skips(parts)
    return summaries, oversized


def summarize_calendar_parts_with_skips(parts: list[str]) -> tuple[list[str], int, int]:
    """Summarize VEVENT items; count parts over the byte cap and omitted dates.

    A DTSTART or DTEND that is present but cannot be read as a date is left out
    of its event's summary and counted as an unreadable date.
    """
    summaries: list[str] = []
    oversized = 0
    unreadable_dates = 0

    for raw in parts:
        # Pass bytes: icalendar before 7.3.1 reads a single-line str as a
        # file path, and calendar parts come from untrusted mail.
        data = raw.encode("utf-8", "replace")
        if len(data) > MAX_CALENDAR_PARSE_BYTES:
            oversized += 1
            continue
        try:
            cal = Calendar.from_ical(data)
        except Exception:
            continue

        for component in cal.walk("VEVENT"):
            summary = str(component.get("SUMMARY") or "(no summary)").strip()
            raw_start = component.get("DTSTART")
            raw_end = component.get("DTEND")
            start = _to_iso(raw_start)
            end = _to_iso(raw_end)
            unreadable_dates += (raw_start is not None and start is None) + (
                raw_end is not None and end is None
            )

            if start and end:
                summaries.append(f"{summary} ({start} -> {end})")
            elif start:
                summaries.append(f"{summary} ({start})")
            else:
                summaries.append(summary)

    return summaries, oversized, unreadable_dates
