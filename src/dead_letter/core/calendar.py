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

    dt = getattr(value, "dt", None)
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
    summaries: list[str] = []
    oversized = 0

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
            start = _to_iso(component.get("DTSTART"))
            end = _to_iso(component.get("DTEND"))

            if start and end:
                summaries.append(f"{summary} ({start} -> {end})")
            elif start:
                summaries.append(f"{summary} ({start})")
            else:
                summaries.append(summary)

    return summaries, oversized
