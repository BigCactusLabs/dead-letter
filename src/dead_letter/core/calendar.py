"""Calendar extraction and summarization utilities."""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from dead_letter.core._hidden_stats import HiddenTextStats
from dead_letter.core._unicode_hidden import clean_text

# As icalendar unfolds; a fold after a blank line is left to it.
_FOLD_RE = re.compile(r"(?:(?<!\n)\r\n|(?<![\r\n])\n)[ \t]")
_COMPONENT_RE = re.compile(r"(BEGIN|END)[ \t]*:[ \t]*(\S*)", re.IGNORECASE)
_SHOWN_PROPERTY_RE = re.compile(r"(?:SUMMARY|DTSTART|DTEND)[ \t]*[;:]", re.IGNORECASE)


def __getattr__(name: str) -> Any:
    """Load icalendar on the first use of ``Calendar``: most mail has no invitation."""
    if name != "Calendar":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from icalendar import Calendar

    return globals().setdefault(name, Calendar)


def _calendar_class() -> Any:
    """This module's ``Calendar``, including a replacement set on the module."""
    if "Calendar" in globals():
        return globals()["Calendar"]
    return __getattr__("Calendar")


def _without_invisible_text(raw: str, stats: HiddenTextStats) -> str:
    """The calendar text as if its invisible characters had never been in it.

    They can also break a date or a property name, so they go before parsing.
    Only those in event lines that a summary is made from are counted.
    """
    if raw.isascii():
        return raw
    lines: list[str] = []
    components: list[str] = []
    for line in _FOLD_RE.sub("", raw).split("\n"):
        cleaned = clean_text(line, context="header")
        component = _COMPONENT_RE.match(cleaned)
        if component is not None:
            if component[1].upper() == "BEGIN":
                components.append(component[2].upper())
            elif components:
                components.pop()
        elif cleaned != line and components[-1:] == ["VEVENT"] and _SHOWN_PROPERTY_RE.match(cleaned):
            clean_text(line, stats, context="header")
        lines.append(cleaned)
    return "\n".join(lines)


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


def _first_value(value: object) -> object:
    """The first value of a repeated property; icalendar returns a list for one."""
    if isinstance(value, list):
        return value[0] if value else None
    return value


def _read_date(value: object) -> tuple[str | None, bool]:
    """Return the ISO date and whether reading the property failed."""
    try:
        return _to_iso(value), False
    except ValueError:
        # icalendar 7 keeps an unparseable date as a broken property, and
        # reading .dt from it raises BrokenCalendarProperty (a ValueError).
        return None, True


# Calendar parts are untrusted mail. icalendar parses in Python, so a part over
# this many decoded bytes is not summarized (it stays listed as an attachment).
MAX_CALENDAR_PARSE_BYTES = 2 * 1024 * 1024
MAX_CALENDAR_EVENTS = 250
MAX_CALENDAR_SUMMARY_CHARS = 500


def summarize_calendar_parts(parts: list[str]) -> list[str]:
    """Return compact human-readable summaries for VEVENT items."""
    return summarize_calendar_parts_within_cap(parts)[0]


def summarize_calendar_parts_within_cap(parts: list[str]) -> tuple[list[str], int]:
    """Summarize VEVENT items; also count parts skipped by the byte cap."""
    summaries, oversized, _unreadable_dates = summarize_calendar_parts_with_skips(parts)
    return summaries, oversized


def summarize_calendar_parts_with_skips(
    parts: list[str], *, hidden_text_stats: HiddenTextStats | None = None,
) -> tuple[list[str], int, int]:
    """Summarize VEVENT items; count parts over the byte cap and omitted dates.

    A DTSTART or DTEND whose value cannot be parsed is counted as an unreadable
    date. An unreadable DTSTART leaves the event summarized without dates (a
    readable DTEND is not shown on its own); an unreadable DTEND drops only the
    end. Other values that are not single dates are omitted without counting.
    RFC 5545 allows one SUMMARY per event; a repeated SUMMARY uses its first value.
    With ``hidden_text_stats``, invisible characters are removed by the rules for
    header values and counted there.
    """
    if not parts:
        return [], 0, 0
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
        if hidden_text_stats is not None:
            data = _without_invisible_text(raw, hidden_text_stats).encode("utf-8", "replace")
        calendar_class = _calendar_class()  # outside the try: a failed import is no bad part
        try:
            cal = calendar_class.from_ical(data)
        except Exception:
            continue

        event_count = 0
        for component in cal.walk("VEVENT"):
            if event_count >= MAX_CALENDAR_EVENTS:
                break
            event_count += 1
            summary = str(_first_value(component.get("SUMMARY")) or "")
            if hidden_text_stats is not None:
                # Decoding the value can put characters next to each other.
                summary = clean_text(summary, hidden_text_stats, context="header")
            summary = (summary or "(no summary)").strip()
            if len(summary) > MAX_CALENDAR_SUMMARY_CHARS:
                summary = summary[:MAX_CALENDAR_SUMMARY_CHARS].rstrip()
            start, start_failed = _read_date(component.get("DTSTART"))
            end, end_failed = _read_date(component.get("DTEND"))
            unreadable_dates += start_failed + end_failed

            if start and end:
                summaries.append(f"{summary} ({start} -> {end})")
            elif start:
                summaries.append(f"{summary} ({start})")
            else:
                summaries.append(summary)

    return summaries, oversized, unreadable_dates
