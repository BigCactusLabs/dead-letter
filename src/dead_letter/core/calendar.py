"""Bounded calendar (``.ics``) parsing, event extraction and summaries.

A dependency-free reader for the parts of RFC 5545 and RFC 6868 that mail
invitations use. Calendar parts are untrusted mail: every size is capped, a
recurrence rule is never expanded, and a declared time zone is reported as
text and never used to compute a time.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import NamedTuple

from dead_letter.core._hidden_stats import HiddenTextStats
from dead_letter.core._unicode_hidden import clean_text

# A part over this many bytes (as UTF-8) is not parsed; it stays listed as an attachment.
MAX_CALENDAR_PARSE_BYTES = 2 * 1024 * 1024
# Events of one message, over all its calendar parts.
MAX_CALENDAR_EVENTS = 250
MAX_CALENDAR_LINE_CHARS = 65_536
MAX_CALENDAR_NESTING_DEPTH = 16
MAX_CALENDAR_VTIMEZONES = 32
MAX_CALENDAR_SUMMARY_CHARS = 500
MAX_CALENDAR_LOCATION_CHARS = 500
MAX_CALENDAR_ORGANIZER_CHARS = 300
MAX_CALENDAR_ATTENDEE_CHARS = 300
MAX_CALENDAR_ATTENDEES = 50
MAX_CALENDAR_RRULE_CHARS = 500
MAX_CALENDAR_STATUS_CHARS = 64
MAX_CALENDAR_METHOD_CHARS = 64
MAX_CALENDAR_TZID_CHARS = 128
MAX_CALENDAR_DESCRIPTION_CHARS = 4_000
# Organizer, attendee, location, description, rrule and vtimezone text of one message.
MAX_CALENDAR_AGGREGATE_TEXT_CHARS = 32_768

NO_SUMMARY = "(no summary)"

# A line break and the one space or tab after it, also across blank lines. The
# lookbehinds let a match start only at the first line break of a run, so a
# long run of them stays linear.
_FOLD = r"(?:(?<!\n)\r\n|(?<![\r\n])\n)(?:\r?\n)*+[ \t]"
_FOLD_RE = re.compile(_FOLD)
_FOLD_BYTES_RE = re.compile(_FOLD.encode("ascii"))

_NAME_RE = re.compile(r"([A-Za-z0-9-]+)[ \t]*(?=[;:])")
# One parameter with the ";" before it. Quoted text can hold ":", ";" and ",".
_PARAMETER_RE = re.compile(r''';([^=;:"]*)(?:=((?:"[^"]*"|[^";:]+)*+))?''')
_CARET_RE = re.compile(r"\^([n^'])")
_CARET_TEXT = {"n": "\n", "^": "^", "'": '"'}
# "\:" is not in RFC 5545, but some producers write it.
_TEXT_ESCAPE_RE = re.compile(r"\\([\\,;:nN])")
_SPACE_RE = re.compile(r"\s+")
_TOKEN_RE = re.compile(r"[A-Za-z0-9-]+")
_MAILTO_RE = re.compile(r"mailto:", re.IGNORECASE)

_DATE_RE = re.compile(r"[0-9]{8}")
_DATE_TIME_RE = re.compile(r"([0-9]{8})T([0-9]{6})(Z?)")
_TIME_RE = re.compile(r"(?:[01][0-9]|2[0-3])[0-5][0-9][0-5][0-9]Z?")
_DURATION_RE = re.compile(r"[+-]?P(?=.*[0-9])(?:[0-9]+W)?(?:[0-9]+D)?(?:T(?:[0-9]+H)?(?:[0-9]+M)?(?:[0-9]+S)?)?")
_UTC_OFFSET_RE = re.compile(r"[+-](?:[01][0-9]|2[0-3])[0-5][0-9](?:[0-5][0-9])?")

# The properties read from each component. Everything else is skipped unparsed.
_OBSERVANCES = frozenset({"STANDARD", "DAYLIGHT"})
_OBSERVANCE_PROPERTIES = frozenset({"TZOFFSETTO", "TZOFFSETFROM", "TZNAME"})
_PROPERTIES = {
    "VCALENDAR": frozenset({"METHOD"}),
    "VEVENT": frozenset({
        "SUMMARY", "DTSTART", "DTEND", "ORGANIZER", "ATTENDEE", "LOCATION", "DESCRIPTION", "RRULE", "STATUS",
    }),
    "VTIMEZONE": frozenset({"TZID"}),
}
# A repeated one of these is counted, and never read in place of the first.
_FIRST_ONLY = frozenset({"SUMMARY", "DTSTART", "DTEND"})
# Event text besides the description that is reported when it was cut. A long
# SUMMARY is documented to be cut without a warning.
_REPORTED_WHEN_CUT = frozenset({"ORGANIZER", "ATTENDEE", "LOCATION", "RRULE"})


def unfold_calendar_bytes(data: bytes) -> bytes:
    """Unfold content lines before decoding, for a charset that extends ASCII.

    RFC 5545 lets a producer fold between the bytes of one character; decoding
    first would read each half as a damaged character.
    """
    return _FOLD_BYTES_RE.sub(b"", data)


class ContentLine(NamedTuple):
    """``NAME *(";" PARAM) ":" VALUE``: upper-case names, decoded parameters, raw value."""

    name: str
    params: dict[str, str]
    value: str


def parse_content_line(line: str) -> ContentLine | None:
    """Parse one unfolded content line, or return ``None`` when it is not one.

    Quotes are removed from parameter values and RFC 6868 caret sequences
    decoded. The value is returned as written: only the reader of a property
    knows whether it is TEXT. A repeated parameter keeps its first value.
    """
    match = _NAME_RE.match(line)
    if match is None:
        return None
    name = match[1].upper()
    position = match.end()
    params: dict[str, str] = {}
    while line.startswith(";", position):
        match = _PARAMETER_RE.match(line, position)
        if match is None:
            return None
        value = (match[2] or "").strip().replace('"', "")
        params.setdefault(match[1].strip().upper(), _CARET_RE.sub(lambda m: _CARET_TEXT[m[1]], value))
        position = match.end()
    if not line.startswith(":", position):
        return None  # An unpaired quote, or no value.
    return ContentLine(name, params, line[position + 1:])


def unescape_text(value: str) -> str:
    """Decode the backslash escapes of an RFC 5545 TEXT value."""
    return _TEXT_ESCAPE_RE.sub(lambda m: "\n" if m[1] in "nN" else m[1], value)


@dataclass(slots=True)
class CalendarEvent:
    """One ``VEVENT``: its one-line summary, front matter entry and description.

    ``full_description`` is the whole text of a truncated description, only to
    compare it. It is ``None`` when the description is not truncated, and when
    its content line was itself cut, so that the whole text is not known.
    """

    line: str
    front_matter: dict[str, object]
    description: str = ""
    description_truncated: bool = False
    full_description: str | None = field(default=None, repr=False)

    @property
    def summary(self) -> str:
        return str(self.front_matter["summary"])


@dataclass(slots=True)
class CalendarExtraction:
    """The events of a message's calendar parts and what was left out of them.

    ``text_truncated`` covers every field but a description that was cut and
    still has text, which its event reports itself.
    """

    events: list[CalendarEvent] = field(default_factory=list)
    oversized_parts: int = 0
    unreadable_dates: int = 0
    text_truncated: bool = False


def _add_stats(total: HiddenTextStats, added: HiddenTextStats) -> None:
    total.count += added.count
    total.reasons.update(added.reasons)


@dataclass(slots=True)
class _Calendar:
    """What one ``VCALENDAR`` declares for the events directly or indirectly inside it."""

    method: str = ""
    zones: dict[str, dict[str, object]] = field(default_factory=dict)
    cut_zones: set[str] = field(default_factory=set)
    events: list[_Component] = field(default_factory=list)
    stats: HiddenTextStats = field(default_factory=HiddenTextStats)


@dataclass(slots=True)
class _Component:
    """An open component with the properties read from it, not from those nested in it."""

    name: str
    calendar: _Calendar
    wanted: frozenset[str]
    first: dict[str, ContentLine] = field(default_factory=dict)
    repeated: set[str] = field(default_factory=set)
    # Names in ``first`` with a blank value, which a later line may replace.
    blank: set[str] = field(default_factory=set)
    # Names whose retained line lost text to MAX_CALENDAR_LINE_CHARS, and those
    # of lines so long that the rest of them cannot be read.
    cut: set[str] = field(default_factory=set)
    lost: set[str] = field(default_factory=set)
    attendees: list[ContentLine] = field(default_factory=list)
    attendee_count: int = 0
    observances: dict[str, _Component] = field(default_factory=dict)
    stats: HiddenTextStats = field(default_factory=HiddenTextStats)

    def add(self, line: ContentLine, cut: bool) -> None:
        name = line.name
        if name == "ATTENDEE":
            if line.value.strip() or line.params.get("CN", "").strip():
                self.attendee_count += 1
                if self.attendee_count <= MAX_CALENDAR_ATTENDEES:
                    self.attendees.append(line)
                    if cut:
                        self.cut.add(name)
            elif cut and self.attendee_count < MAX_CALENDAR_ATTENDEES:
                self.lost.add(name)
            return
        if name == "METHOD":
            method = line.value.strip()
            if not self.calendar.method and _TOKEN_RE.fullmatch(method):
                self.calendar.method = method[:MAX_CALENDAR_METHOD_CHARS].upper()
            return
        if name in self.first:
            if name in _FIRST_ONLY:
                self.repeated.add(name)
                return
            if name not in self.blank or not line.value.strip():
                return
            self.blank.discard(name)
            self.cut.discard(name)
        elif not line.value.strip():
            self.blank.add(name)
        self.first[name] = line
        if cut:
            self.cut.add(name)

    def value(self, name: str) -> str:
        line = self.first.get(name)
        return "" if line is None else line.value


def _lines(text: str, strip_hidden: bool) -> Iterator[tuple[str, HiddenTextStats | None, bool]]:
    """Each unfolded, non-empty content line, its removed characters if any, and whether it was cut.

    A line is cut when text, not only white space, is over ``MAX_CALENDAR_LINE_CHARS``.

    Invisible characters can break a name or a date, so they go before
    parsing. A line that starts with white space only after they are gone is
    a continuation, as if they had never been there.
    """
    lines = _FOLD_RE.sub("", text).split("\n")
    if not strip_hidden or clean_text(text, context="header") == text:
        for line in lines:
            line = line.removesuffix("\r")
            if line:
                yield line[:MAX_CALENDAR_LINE_CHARS], None, bool(line[MAX_CALENDAR_LINE_CHARS:].strip())
        return
    pieces: list[str] = []
    size = 0
    cut = False
    removed: HiddenTextStats | None = None
    for raw in lines:
        raw = raw.removesuffix("\r")
        line = clean_text(raw, context="header")
        cleaned = line != raw
        if pieces and cleaned and line[:1] in (" ", "\t"):
            line = line[1:]
        else:
            if size:
                yield "".join(pieces), removed, cut
            pieces, size, cut, removed = [], 0, False, None
        cut = cut or bool(line[MAX_CALENDAR_LINE_CHARS - size:].strip())
        line = line[:MAX_CALENDAR_LINE_CHARS - size]
        pieces.append(line)
        size += len(line)
        if cleaned:
            removed = removed or HiddenTextStats()
            clean_text(raw, removed, context="header")
    if size:
        yield "".join(pieces), removed, cut


def _parse_calendars(text: str, *, max_events: int, strip_hidden: bool) -> list[_Calendar]:
    """The calendars of one part that hold a complete ``VEVENT``, at most ``max_events`` in all.

    Lines that cannot be read are skipped. Components nested deeper than
    ``MAX_CALENDAR_NESTING_DEPTH`` are skipped whole. ``END`` closes the
    nearest open component of its name; one left open inside it is dropped.
    """
    outside = _Calendar()  # For events without a VCALENDAR around them.
    calendars: list[_Calendar] = []
    stack: list[_Component] = []
    too_deep = events = 0
    for line, removed, cut in _lines(text.removeprefix("\ufeff").lstrip(), strip_hidden):
        match = _NAME_RE.match(line)
        if match is None:
            continue
        name = match[1].upper()
        if name not in ("BEGIN", "END"):
            if too_deep or not stack or name not in stack[-1].wanted:
                continue
            parsed = parse_content_line(line)
            if parsed is not None:
                stack[-1].add(parsed, cut)
                if removed is not None:
                    _add_stats(stack[-1].stats, removed)
            elif cut and (name != "ATTENDEE" or stack[-1].attendee_count < MAX_CALENDAR_ATTENDEES):
                stack[-1].lost.add(name)
            continue
        parsed = parse_content_line(line)
        if parsed is None:
            continue
        kind = parsed.value.strip().upper()
        parent = stack[-1] if stack else None
        if name == "BEGIN":
            if too_deep or len(stack) >= MAX_CALENDAR_NESTING_DEPTH:
                too_deep += 1
                continue
            wanted = _PROPERTIES.get(kind, frozenset())
            if kind in _OBSERVANCES and parent is not None and parent.name == "VTIMEZONE":
                wanted = _OBSERVANCE_PROPERTIES
            elif kind == "VEVENT" and events >= max_events:
                wanted = frozenset()
            if kind == "VCALENDAR":
                calendar = _Calendar()
                stack.append(_Component(kind, calendar, wanted, stats=calendar.stats))
            else:
                stack.append(_Component(kind, parent.calendar if parent is not None else outside, wanted))
            continue
        if too_deep:
            too_deep -= 1
            continue
        if not any(component.name == kind for component in stack):
            continue
        while (closed := stack.pop()).name != kind:
            pass
        calendar = closed.calendar
        if kind == "VEVENT":
            if events < max_events:
                events += 1
                if not calendar.events:
                    calendars.append(calendar)
                calendar.events.append(closed)
        elif kind == "VTIMEZONE":
            _add_zone(closed, strip_hidden)
        elif kind in _OBSERVANCES and stack and stack[-1].name == "VTIMEZONE":
            # A zone with its history lists observances in order: keep the latest.
            stack[-1].observances[kind] = closed
            _add_stats(stack[-1].stats, closed.stats)
    return calendars


def _single_line(value: str, stats: HiddenTextStats | None = None) -> str:
    """``value`` on one line. Decoding can put characters next to each other, so it is cleaned again."""
    if stats is not None:
        value = clean_text(value, stats, context="header")
    return _SPACE_RE.sub(" ", value).strip()


def _add_zone(component: _Component, strip_hidden: bool) -> None:
    """Record a ``VTIMEZONE`` as declared, by its full TZID. Nothing is computed from it."""
    zones = component.calendar.zones
    stats = component.stats
    cleaned = stats if strip_hidden else None
    tzid = _single_line(unescape_text(component.value("TZID")), cleaned)
    if not tzid or tzid in zones or len(zones) >= MAX_CALENDAR_VTIMEZONES:
        return
    zone: dict[str, object] = {"tzid": tzid[:MAX_CALENDAR_TZID_CHARS].rstrip()}
    cut = len(tzid) > MAX_CALENDAR_TZID_CHARS or "TZID" in component.cut
    for kind, prefix in (("STANDARD", "standard"), ("DAYLIGHT", "daylight")):
        observance = component.observances.get(kind)
        if observance is None:
            continue
        for name, key in (("TZOFFSETTO", "offset_to"), ("TZOFFSETFROM", "offset_from")):
            offset = observance.value(name).strip()
            if _UTC_OFFSET_RE.fullmatch(offset):
                zone[f"{prefix}_{key}"] = offset
        label = _single_line(unescape_text(observance.value("TZNAME")), cleaned)
        if label:
            zone[f"{prefix}_name"] = label[:MAX_CALENDAR_TZID_CHARS].rstrip()
        cut = (
            cut
            or len(label) > MAX_CALENDAR_TZID_CHARS
            or "TZNAME" in observance.cut
            or "TZNAME" in observance.lost
        )
    zones[tzid] = zone
    if cut:
        component.calendar.cut_zones.add(tzid)
    _add_stats(component.calendar.stats, stats)


class _Date(NamedTuple):
    text: str = ""
    tzid: str = ""
    unreadable: bool = False


def _iso_date(value: str) -> tuple[str, bool]:
    """The ISO form of a DATE or DATE-TIME (empty when it is neither), and whether it is local time."""
    try:
        if _DATE_RE.fullmatch(value):
            return date(int(value[:4]), int(value[4:6]), int(value[6:])).isoformat(), False
        match = _DATE_TIME_RE.fullmatch(value)
        if match is not None:
            day, time = match[1], match[2]
            moment = datetime(
                int(day[:4]), int(day[4:6]), int(day[6:]), int(time[:2]), int(time[2:4]), int(time[4:]),
            )
            return moment.isoformat() + ("+00:00" if match[3] else ""), not match[3]
    except ValueError:
        pass
    return "", False


def _read_date(event: _Component, name: str, stats: HiddenTextStats | None) -> _Date:
    """A DTSTART or DTEND. A readable value that is no single date is left out, not unreadable."""
    line = event.first.get(name)
    if line is None or name in event.repeated:
        return _Date()
    kind = line.params.get("VALUE", "").upper()
    if kind == "TEXT":
        return _Date()
    text, local = _iso_date(line.value) if kind not in ("PERIOD", "TIME") else ("", False)
    if text:
        # RFC 5545 gives TZID no meaning on a DATE or a UTC time.
        return _Date(text, _single_line(line.params.get("TZID", ""), stats) if local else "")
    start, slash, end = line.value.partition("/")
    if slash:
        readable = kind != "TIME" and bool(_iso_date(start)[0] and (_iso_date(end)[0] or _DURATION_RE.fullmatch(end)))
    else:
        readable = kind != "PERIOD" and bool(
            _TIME_RE.fullmatch(start) or (kind != "TIME" and _DURATION_RE.fullmatch(start))
        )
    return _Date(unreadable=not readable)


class _RichText:
    """Applies the cap of each field and the cap on all rich text of a message."""

    __slots__ = ("left", "truncated")

    def __init__(self) -> None:
        self.left = MAX_CALENDAR_AGGREGATE_TEXT_CHARS
        self.truncated = False

    def take(self, text: str, cap: int) -> str:
        """``text`` cut to its own cap, or nothing once the message's cap is reached."""
        if len(text) > cap:
            self.truncated = True
            text = text[:cap].rstrip()
        return text if self.reserve(len(text)) else ""

    def reserve(self, size: int) -> bool:
        if size > self.left:
            self.left = 0
            self.truncated = True
            return False
        self.left -= size
        return True

    def description(self, text: str) -> tuple[str, bool]:
        """As much of a description as fits, and whether it was cut."""
        kept = text[:min(MAX_CALENDAR_DESCRIPTION_CHARS, self.left)]
        cut = len(kept) < len(text)
        self.left -= len(kept)
        if cut:
            kept = kept.rstrip()
            self.truncated = self.truncated or not kept
        return kept, cut


def _person(line: ContentLine, stats: HiddenTextStats | None, *roles: str) -> tuple[str, str]:
    """A calendar user's name, and the address and given parameters after it."""
    address = _single_line(line.value, stats)
    scheme = _MAILTO_RE.match(address)
    if scheme is not None:
        address = address[scheme.end():].strip()
    name = _single_line(line.params.get("CN", ""), stats)
    if name.casefold() == address.casefold():
        name = ""
    if name and address:
        address = f"<{address}>"
    details = [_single_line(line.params.get(role, ""), stats).upper() for role in roles]
    shown = ", ".join(detail for detail in details if detail)
    return name, " ".join(filter(None, (address, f"({shown})" if shown else "")))


def _take_person(rich: _RichText, person: tuple[str, str], cap: int) -> str:
    """A person within ``cap`` characters; a long name is cut before the address."""
    name, rest = person
    room = cap - len(rest) - 1
    if name and rest and len(name) > room > 0:
        rich.truncated = True
        name = name[:room].rstrip()
    return rich.take(" ".join(filter(None, (name, rest))), cap)


def _build_event(
    event: _Component, calendar: _Calendar, rich: _RichText, stats: HiddenTextStats | None,
) -> tuple[CalendarEvent, int]:
    """The extracted event and how many of its dates could not be read."""

    def text(name: str) -> str:
        value = unescape_text(event.value(name))
        return (clean_text(value, stats, context="header") if stats is not None else value).strip()

    summary = text("SUMMARY")[:MAX_CALENDAR_SUMMARY_CHARS].rstrip() or NO_SUMMARY
    start = _read_date(event, "DTSTART", stats)
    end = _read_date(event, "DTEND", stats)
    unreadable = start.unreadable + end.unreadable
    if not start.text:
        start = end = _Date()
    entry: dict[str, object] = {"summary": summary}
    tzid = start.tzid[:MAX_CALENDAR_TZID_CHARS].rstrip()
    end_tzid = end.tzid[:MAX_CALENDAR_TZID_CHARS].rstrip() if end.tzid != start.tzid else ""
    for key, value in (("start", start.text), ("end", end.text), ("tzid", tzid), ("end_tzid", end_tzid)):
        if value:
            entry[key] = value
    if (
        max(len(start.tzid), len(end.tzid)) > MAX_CALENDAR_TZID_CHARS
        or event.cut & _REPORTED_WHEN_CUT
        or event.lost & (_REPORTED_WHEN_CUT | {"DESCRIPTION"})
    ):
        rich.truncated = True
    zone_name = start.tzid if start.tzid in calendar.zones else end.tzid
    zone = calendar.zones.get(zone_name)
    if zone is not None and rich.reserve(sum(len(str(value)) for value in zone.values())):
        entry["vtimezone"] = dict(zone)
        rich.truncated = rich.truncated or zone_name in calendar.cut_zones
    if calendar.method:
        entry["method"] = calendar.method
    status = _single_line(event.value("STATUS"), stats).upper()[:MAX_CALENDAR_STATUS_CHARS].rstrip()
    if status:
        entry["status"] = status
    if "ORGANIZER" in event.first:
        organizer = _take_person(rich, _person(event.first["ORGANIZER"], stats), MAX_CALENDAR_ORGANIZER_CHARS)
        if organizer:
            entry["organizer"] = organizer
    location = rich.take(text("LOCATION"), MAX_CALENDAR_LOCATION_CHARS)
    if location:
        entry["location"] = location
    rrule = rich.take(_single_line(event.value("RRULE"), stats), MAX_CALENDAR_RRULE_CHARS)
    if rrule:
        entry["rrule"] = rrule
    if event.attendee_count:
        entry["attendee_count"] = event.attendee_count
        attendees: list[str] = []
        for line in event.attendees:
            attendee = _take_person(rich, _person(line, stats, "PARTSTAT", "ROLE"), MAX_CALENDAR_ATTENDEE_CHARS)
            if attendee:
                attendees.append(attendee)
        if attendees:
            entry["attendees"] = attendees
    full = text("DESCRIPTION")
    description, cut = rich.description(full)
    if "DESCRIPTION" in event.cut:
        rich.truncated = rich.truncated or not description
        return CalendarEvent(_event_line(summary, start, end, tzid, end_tzid), entry, description, True), unreadable
    return CalendarEvent(
        _event_line(summary, start, end, tzid, end_tzid), entry, description, cut, full if cut else None,
    ), unreadable


def _event_line(summary: str, start: _Date, end: _Date, tzid: str, end_tzid: str) -> str:
    if not start.text:
        return summary
    zone = f" [{tzid}]" if tzid else ""
    if not end.text:
        return f"{summary} ({start.text}{zone})"
    if end.tzid == start.tzid:
        return f"{summary} ({start.text} -> {end.text}{zone})"
    end_zone = f" [{end_tzid}]" if end_tzid else ""
    return f"{summary} ({start.text}{zone} -> {end.text}{end_zone})"


def extract_calendar_events(
    parts: list[str], *, hidden_text_stats: HiddenTextStats | None = None,
) -> CalendarExtraction:
    """Extract every ``VEVENT`` of a message's calendar parts, within the caps above.

    A DTSTART or DTEND whose value cannot be parsed is counted as an unreadable
    date. An unreadable DTSTART leaves the event without dates (a readable
    DTEND is not shown on its own); an unreadable DTEND drops only the end.
    Other values that are not single dates are omitted without counting. A
    local time keeps its wall-clock value next to the TZID it names: neither a
    VTIMEZONE in the mail nor the platform's time zones change it. Of a
    repeated property the first is used. With ``hidden_text_stats``, invisible
    characters are removed by the rules for header values from every extracted
    property, and counted there.
    """
    result = CalendarExtraction()
    rich = _RichText()
    for part in parts:
        data = part.encode("utf-8", "replace")
        if len(data) > MAX_CALENDAR_PARSE_BYTES:
            result.oversized_parts += 1
            continue
        calendars = _parse_calendars(
            data.decode("utf-8"),
            max_events=MAX_CALENDAR_EVENTS - len(result.events),
            strip_hidden=hidden_text_stats is not None,
        )
        for calendar in calendars:
            if hidden_text_stats is not None:
                _add_stats(hidden_text_stats, calendar.stats)
            for component in calendar.events:
                if hidden_text_stats is not None:
                    _add_stats(hidden_text_stats, component.stats)
                event, unreadable = _build_event(component, calendar, rich, hidden_text_stats)
                result.events.append(event)
                result.unreadable_dates += unreadable
    result.text_truncated = rich.truncated
    return result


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

    See :func:`extract_calendar_events` for the rules.
    """
    found = extract_calendar_events(parts, hidden_text_stats=hidden_text_stats)
    return [event.line for event in found.events], found.oversized_parts, found.unreadable_dates
