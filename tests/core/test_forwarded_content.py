"""Forwarded content is kept in latest mode and sectioned in structured mode."""

from __future__ import annotations

import json
import random
import re
from email.message import EmailMessage
from pathlib import Path

import pytest
from markdown_it import MarkdownIt

from dead_letter.core import convert, text_conversation
from dead_letter.core._pipeline import _build_pipeline_snapshot
from dead_letter.core.forwarding import (
    FORWARD_MARKER_PATTERNS,
    FORWARD_MARKER_RE,
    _HARD_BREAK_RE,
    _unwrap_emphasis,
    is_forward_marker_line,
    parse_forward_headers,
)
from dead_letter.core.html_conversation import segment_html_conversation
from dead_letter.core.text_conversation import segment_text_conversation
from dead_letter.core.types import ConversationZone, ConvertOptions, ThreadMode, ThreadOrder, ZoneKind
from dead_letter.core.zone_cleanup import cleanup_zones
from tests.timing import reference_seconds

FIXTURES = Path(__file__).parent / "fixtures"
MARKER_LINE = "---------- Forwarded message ---------"


def _body(name: str, tmp_path: Path, **options: object) -> tuple[str, str]:
    output = tmp_path / f"{name}.md"
    result = convert(FIXTURES / name, output=output, options=ConvertOptions(**options))
    assert result.success, result.error
    assert result.output is not None
    _, front_matter, body = Path(result.output).read_text(encoding="utf-8").split("---\n", 2)
    return front_matter, body


def _positions(text: str, needles: list[str]) -> list[int]:
    positions = [text.index(needle) for needle in needles]
    assert positions == sorted(positions), positions
    return positions


# --- Shared marker constant -------------------------------------------------


@pytest.mark.parametrize("thread_mode", ["latest", "structured"])
@pytest.mark.parametrize("line_ending", [b"\r\n", b"\r"])
def test_plain_forward_line_endings_strip_signatures(
    tmp_path: Path, thread_mode: str, line_ending: bytes
) -> None:
    lf_source = FIXTURES / "plain_forward_signatures.eml"
    source = tmp_path / "forward.eml"
    crlf = (FIXTURES / "plain_forward_signatures_crlf.eml").read_bytes()
    assert crlf == lf_source.read_bytes().replace(b"\n", b"\r\n")
    outputs = []
    for index, payload in enumerate((lf_source.read_bytes(), crlf.replace(b"\r\n", line_ending))):
        source.write_bytes(payload)
        output = tmp_path / f"forward-{index}.md"
        result = convert(
            source, output=output,
            options=ConvertOptions(thread_mode=thread_mode, strip_signatures=True),
        )
        assert result.success, result.error
        rendered = output.read_bytes()
        assert b"FYI below." in rendered
        assert b"Forwarded body." in rendered
        assert b"Bob Sender" not in rendered
        assert b"Carol Example" not in rendered
        assert b"Carol Corp" not in rendered
        assert b"\r" not in rendered
        outputs.append(rendered)
    assert outputs[0] == outputs[1]


@pytest.mark.parametrize(
    "name", ["plain_forward_signature_then_forward", "plain_apple_forward_quoted"]
)
def test_existing_plain_forward_crlf_matches_lf(tmp_path: Path, name: str) -> None:
    original = (FIXTURES / f"{name}.eml").read_bytes()
    lf_source = tmp_path / "forward-lf.eml"
    lf_source.write_bytes(original.replace(b"\r\n", b"\n"))
    crlf_source = FIXTURES / f"{name}_crlf.eml"
    assert crlf_source.read_bytes() == lf_source.read_bytes().replace(b"\n", b"\r\n")
    outputs = []
    source = tmp_path / "forward.eml"
    for index, payload in enumerate((lf_source.read_bytes(), crlf_source.read_bytes())):
        source.write_bytes(payload)
        output = tmp_path / f"forward-{index}.md"
        result = convert(source, output=output)
        assert result.success, result.error
        outputs.append(output.read_bytes())
    assert b"\r" not in outputs[1]
    assert outputs[0] == outputs[1]


def test_plain_crlf_signature_without_forward_still_strips(tmp_path: Path) -> None:
    source = tmp_path / "plain.eml"
    message = (FIXTURES / "plain_forward_signatures_crlf.eml").read_bytes()
    source.write_bytes(message.split(b"---------- Forwarded message", 1)[0])
    output = tmp_path / "plain.md"
    result = convert(source, output=output, options=ConvertOptions(strip_signatures=True))
    assert result.success, result.error
    rendered = output.read_bytes()
    assert b"FYI below." in rendered
    assert b"Bob Sender" not in rendered
    assert b"\r" not in rendered


@pytest.mark.parametrize(
    "line",
    [
        "---------- Forwarded message ---------",
        "---------- Forwarded message ----------",
        "-------- Forwarded Message --------",
        "-- Forwarded message --",
        "Begin forwarded message:",
        "---------- Forwarded message ---------  ",
        "---------- Forwarded message ---------\\",
        "---------- Forwarded\u00a0message ---------",
        "> Begin forwarded message:",
        "-------- Weitergeleitete Nachricht --------",
        "-------- Message transféré --------",
        "----- Messaggio inoltrato -----",
        "-------- 转发的消息 --------",
        "Anfang der weitergeleiteten Nachricht:",
        "Début du message réexpédié :",
        "下面是被转发的邮件：",
        "下面是被转发的邮件:",
        "開始轉寄郵件：",
        "開始轉寄郵件:",
        "전달된 메시지 시작:",
    ],
)
def test_forward_marker_lines_recognized(line: str) -> None:
    assert is_forward_marker_line(line)


@pytest.mark.parametrize(
    "line",
    [
        "Forwarded message",
        "- Forwarded message -",
        "On Thu, Mar 5, 2026 Alice wrote:",
        "-----Original Message-----",
        "Fwd: Vendor Note",
        "",
    ],
)
def test_non_marker_lines_rejected(line: str) -> None:
    assert not is_forward_marker_line(line)


def test_marker_patterns_drive_plain_regex() -> None:
    # Adding a marker is one tuple entry; the compiled regex must be built from it.
    assert len(FORWARD_MARKER_PATTERNS) >= 2
    for pattern in FORWARD_MARKER_PATTERNS:
        assert pattern in FORWARD_MARKER_RE.pattern


def test_apple_bold_header_block_ends_at_plain_header_like_line() -> None:
    text = (
        "**From:** Shop <shop@example.com>\n\n**Subject:** **Receipt**\n\n"
        "Date: Friday is the pickup day\n\nThank you."
    )
    parsed = parse_forward_headers(text)
    assert parsed is not None
    fields, rest = parsed
    assert fields == {"from": "Shop <shop@example.com>", "subject": "Receipt"}
    assert rest == "Date: Friday is the pickup day\n\nThank you."


def test_forward_heading_keeps_literal_emphasis_delimiters() -> None:
    text = "From: deploy__bot <a**b@example.com>\nSubject: deploy__prod **now\n\nBody"
    for markdown in (True, False):
        parsed = parse_forward_headers(text, markdown=markdown)
        assert parsed is not None
        fields, _rest = parsed
        assert fields["from"] == "deploy__bot <a**b@example.com>"
        assert fields["subject"] == "deploy__prod **now"

    wrapped = "From: **Dave** <dave@example.com>\nSubject: __Budget__\n\nBody"
    parsed = parse_forward_headers(wrapped, markdown=False)
    assert parsed is not None
    assert parsed[0]["subject"] == "__Budget__"
    parsed = parse_forward_headers(wrapped)
    assert parsed is not None
    assert parsed[0] == {"from": "Dave <dave@example.com>", "subject": "Budget"}


@pytest.mark.parametrize(
    "subject_html",
    [
        "Budget &lt;draft&gt; v2",
        "AT&amp;amp;T",
        "C:\\&lt;dir&gt;",
        "x \\\\&lt;y&gt;",
    ],
    ids=["angle-brackets", "literal-entity", "backslash-before-angle", "backslash-pair-before-angle"],
)
def test_html_forward_heading_escapes_once(tmp_path: Path, subject_html: str) -> None:
    message = EmailMessage()
    message["From"] = "me@example.com"
    message["Subject"] = "Fwd: budget"
    message.set_content(
        f'<div>FYI</div><div class="gmail_quote"><div class="gmail_attr">{MARKER_LINE}<br>'
        f"From: Bob &lt;bob@example.com&gt;<br>Subject: {subject_html}<br></div>"
        "<div>Numbers inside.</div></div>",
        subtype="html",
    )
    source = tmp_path / "fwd.eml"
    source.write_bytes(bytes(message))
    output = tmp_path / "out.md"
    result = convert(
        source, output=output, options=ConvertOptions(thread_mode="structured")
    )
    assert result.success
    heading = next(
        line
        for line in output.read_text(encoding="utf-8").splitlines()
        if line.startswith("## Forwarded")
    )
    rendered = MarkdownIt().render(heading).strip()
    # The heading renders back to the HTML text the subject came from.
    assert rendered.endswith(f" — {subject_html}</h2>")
    assert 'href="mailto:bob@example.com"' in rendered


def test_plain_text_forward_heading_keeps_underscores(tmp_path: Path) -> None:
    message = EmailMessage()
    message["From"] = "me@example.com"
    message["Subject"] = "Fwd: deploy"
    message["Date"] = "Mon, 28 Sep 2026 10:00:00 +0000"
    message.set_content(
        "FYI\n\n---------- Forwarded message ---------\n"
        "From: Ops <ops@example.com>\nSubject: deploy__prod\n\nShipped."
    )
    source = tmp_path / "fwd.eml"
    source.write_bytes(bytes(message))
    result = convert(source, output=tmp_path / "out.md", options=ConvertOptions(thread_mode="structured"))
    assert result.success
    assert "— deploy__prod" in (tmp_path / "out.md").read_text(encoding="utf-8")


def test_parse_forward_headers_requires_from() -> None:
    parsed = parse_forward_headers("From: A <a@example.com>  \nDate: today  \nSubject: Hi\n\nBody")
    assert parsed is not None
    fields, rest = parsed
    assert fields == {"from": "A <a@example.com>", "date": "today", "subject": "Hi"}
    assert rest == "Body"
    assert parse_forward_headers("Subject: Hi\n\nBody") is None


# --- Segmentation units ------------------------------------------------------


def _fwd(n: int, inner: str = "") -> str:
    return (
        f'<div class="gmail_quote"><div class="gmail_attr">{MARKER_LINE}<br>'
        f"From: P{n} &lt;p{n}@example.com&gt;<br>Subject: S{n}<br></div>"
        f"<div>Body {n}.</div>{inner}</div>"
    )


def _kinds(html: str) -> list[ZoneKind]:
    return [zone.kind for zone in segment_html_conversation(html).zones]


def test_gmail_attr_without_dashed_separator_or_attribution_is_body() -> None:
    # A gmail_attr alone is not evidence of either a reply or a forward.
    html = (
        '<div>Note.</div><div class="gmail_quote gmail_quote_container">'
        '<div class="gmail_attr">Nachricht weitergeleitet<br>Von: A</div><div>Body.</div></div>'
    )
    assert _kinds(html) == [ZoneKind.BODY]


def test_forward_separator_precedes_direct_blockquote_reply_evidence() -> None:
    html = (
        '<div>Note.</div><div class="gmail_quote gmail_quote_container">'
        f'<div class="gmail_attr">{MARKER_LINE}<br></div>'
        '<blockquote class="gmail_quote">Old.</blockquote></div>'
    )
    assert _kinds(html) == [ZoneKind.BODY, ZoneKind.FORWARDED_BODY]


def test_legacy_gmail_forward_is_leading_separator_text() -> None:
    html = (
        f'<div>Note.</div><div class="gmail_quote">{MARKER_LINE}<br>'
        'From: <b class="gmail_sendername">Bob</b><br><div>Body.</div></div>'
    )
    assert _kinds(html) == [ZoneKind.BODY, ZoneKind.FORWARDED_BODY]


@pytest.mark.parametrize(
    "quote",
    [
        # Attribution plus a reply blockquote that is unclassed or not a direct child.
        '<div class="gmail_attr">On Wed, Mar 4, 2026 Bob &lt;<a>bob@example.com</a>&gt; wrote:<br></div>'
        '<blockquote style="margin:0">Old.</blockquote>',
        '<div class="gmail_attr">Le mer. 4 mars 2026, Bob a\u00a0écrit\u00a0:<br></div>'
        '<div><blockquote class="gmail_quote">Old.</blockquote></div>',
        # Chinese attribution ending in a fullwidth colon.
        '<div class="gmail_attr">Bob &lt;bob@example.com&gt; 于2026年3月4日周三 09:00写道：<br></div>'
        '<blockquote style="margin:0">Old.</blockquote>',
    ],
)
def test_gmail_attr_ending_in_colon_is_reply(quote: str) -> None:
    html = f'<div>Note.</div><div class="gmail_quote">{quote}</div>'
    assert _kinds(html) == [ZoneKind.BODY, ZoneKind.QUOTED]


def test_gmail_quote_without_attr_or_separator_is_body() -> None:
    html = '<div>Note.</div><div class="gmail_quote"><div>Body.</div></div>'
    assert _kinds(html) == [ZoneKind.BODY]


def test_html_segmentation_splits_nested_forwards_outermost_first() -> None:
    html = "<div>Note.</div>" + _fwd(1, _fwd(2, _fwd(3)))
    result = segment_html_conversation(html)

    kinds = [zone.kind for zone in result.zones]
    assert kinds == [ZoneKind.BODY, *[ZoneKind.FORWARDED_BODY] * 3]
    for index, zone in enumerate(result.zones[1:], start=1):
        assert f"Body {index}." in zone.content
        # Each block excludes the nested forwards that were split out.
        for other in {1, 2, 3} - {index}:
            assert f"Body {other}." not in zone.content
    assert "gmail_forward" in result.rules_triggered


def test_html_segmentation_reply_quote_unaffected() -> None:
    html = '<div>Hi</div><div class="gmail_quote">On Mon Alice wrote:<br>Old</div>'
    result = segment_html_conversation(html)

    assert [zone.kind for zone in result.zones] == [ZoneKind.BODY, ZoneKind.QUOTED]
    assert result.rules_triggered == ["gmail_quote"]


def test_html_segmentation_survives_deep_forward_nesting() -> None:
    html = "<div>Note.</div>"
    for n in range(300, 0, -1):
        html = _fwd(n, html if n != 300 else "")
    result = segment_html_conversation("<div>Top.</div>" + html)

    forwards = [zone for zone in result.zones if zone.kind is ZoneKind.FORWARDED_BODY]
    assert 1 <= len(forwards) <= 64
    # Past the cap, nested forwards stay inside the last block: nothing is lost.
    assert "Body 300." in forwards[-1].content


def test_html_forwards_past_cap_are_kept_once_in_body_before_sections(tmp_path: Path) -> None:
    html = "<div>Note.</div>" + "".join(
        f'<div class="gmail_quote"><div class="gmail_attr">{MARKER_LINE}<br>'
        f"From: P{n} &lt;p{n}@example.com&gt;<br></div><div>Note body from person {n}.</div></div>"
        for n in range(1, 71)
    )
    source = tmp_path / "many.eml"
    source.write_text(
        "From: a@example.com\nTo: b@example.com\nSubject: Fwd\n"
        "Date: Thu, 05 Mar 2026 10:00:00 +0000\nMIME-Version: 1.0\n"
        f"Content-Type: text/html; charset=utf-8\n\n{html}\n",
        encoding="utf-8",
    )
    for mode in ("latest", "structured"):
        result = convert(source, output=tmp_path / f"{mode}.md", options=ConvertOptions(thread_mode=mode))
        assert result.success, result.error
        body = Path(result.output).read_text(encoding="utf-8")
        needles = [f"Note body from person {n}." for n in range(1, 71)]
        for needle in needles:
            assert body.count(needle) == 1, (mode, needle)
        # Only the first 64 become sections; the remaining forwards stay
        # in BODY, which renders before those sections.
        _positions(body, needles[64:] + needles[:64])


def test_marker_patterns_do_not_span_lines() -> None:
    assert not FORWARD_MARKER_RE.search("----\n\nForwarded message\n----")


@pytest.mark.parametrize(
    "text",
    [
        # Outlook reply history containing a localized separator.
        "Danke!\n\n________________________________\nFrom: Bob <b@example.com>\n"
        "Sent: Wednesday\nTo: Alice\nSubject: WG: P\n\nOld.\n\n"
        "-------- Weitergeleitete Nachricht --------\nVon: Erin\n\nText",
        # Separator-shaped line in prose, not followed by headers.
        "Hello,\nthe old subject said\n----- Mensaje reenviado -----\nand nothing else.\n\n"
        "On Wed, Mar 4, 2026 at 9:00 AM Bob <b@example.com> wrote:\n> Old.",
        # Indented separator inside quoted history.
        "Thanks\n\nOn Wed, Mar 4, 2026 at 9:00 AM Bob <b@example.com> wrote:\n> hi\n"
        f"    {MARKER_LINE}\n> more",
    ],
)
def test_plain_markers_after_reply_boundary_or_in_prose_are_not_forwards(text: str) -> None:
    for split in (False, True):
        zones = segment_text_conversation(text, split_forwards=split).zones
        assert not any(zone.kind is ZoneKind.FORWARD_HEADER for zone in zones)


@pytest.mark.parametrize(
    ("name", "note"),
    [
        ("plain_note_quotes_then_forward.eml", ["You asked:", "can you send the budget?", "Here it is."]),
        ("plain_note_wrote_like_then_forward.eml", ["Per Bob's note below.", "Bob wrote:", "nothing"]),
        ("plain_note_outlook_like_then_forward.eml", ["FYI - see below", "From: Me", "Sent: today"]),
    ],
)
def test_forward_after_note_with_reply_like_lines_is_kept(
    name: str, note: list[str], tmp_path: Path
) -> None:
    _, latest = _body(name, tmp_path)
    front, structured = _body(name, tmp_path, thread_mode="structured")

    _positions(latest, [*note, MARKER_LINE, "From: Dave", "DAVE FORWARDED BODY"])
    assert "thread_messages: 1" in front
    assert "Forwarded message" not in structured
    assert "## Earlier message" not in structured
    _positions(
        structured,
        [*note, "## Forwarded from Dave <dave@example.com> (Wed, Mar 4, 2026) — Budget",
         "To: alice@example.com", "DAVE FORWARDED BODY"],
    )


@pytest.mark.parametrize(
    "name", ["plain_outlook_reply_localized_marker.eml", "plain_outlook_reply_english_marker.eml"]
)
def test_separator_inside_outlook_history_stays_reply(name: str, tmp_path: Path) -> None:
    _, latest = _body(name, tmp_path)
    front, structured = _body(name, tmp_path, thread_mode="structured")

    assert "OLD REPLY HISTORY LINE" not in latest
    assert "## Forwarded" not in structured
    assert "thread_messages: 1" in front
    _positions(structured, ["## From Bob <bob@example.com>", "OLD REPLY HISTORY LINE"])


@pytest.mark.parametrize(
    "attribution",
    [
        "On Mon, Mar 2, 2026 at 9:00 AM Bob <b@example.com> wrote:",
        "On Mon, Mar 2, 2026 at 9:00 AM Bob <b@example.com>\nwrote:",
    ],
)
def test_separator_quoted_under_attribution_is_reply_history(attribution: str) -> None:
    text = f"Thanks\n\n{attribution}\n> hi\n{MARKER_LINE}\nFrom: Dave <d@example.com>\n\nBody"
    for split in (False, True):
        zones = segment_text_conversation(text, split_forwards=split).zones
        assert not any(zone.kind is ZoneKind.FORWARD_HEADER for zone in zones)
        assert any(zone.kind is ZoneKind.QUOTED for zone in zones)


def test_plain_segmentation_splits_every_marker_when_requested() -> None:
    text = f"Note.\n\n{MARKER_LINE}\nFrom: A\n\nOne.\n\nBegin forwarded message:\n\nFrom: B\n\nTwo."
    split = segment_text_conversation(text, split_forwards=True)
    single = segment_text_conversation(text)

    assert [zone.kind for zone in split.zones] == [
        ZoneKind.BODY,
        ZoneKind.FORWARD_HEADER,
        ZoneKind.FORWARDED_BODY,
        ZoneKind.FORWARD_HEADER,
        ZoneKind.FORWARDED_BODY,
    ]
    assert "Two." not in split.zones[2].content
    assert [zone.kind for zone in single.zones] == [
        ZoneKind.BODY,
        ZoneKind.FORWARD_HEADER,
        ZoneKind.FORWARDED_BODY,
    ]
    assert "Two." in single.zones[2].content


def test_plain_quoted_marker_split_only_without_attribution() -> None:
    apple = "See below.\n\n> Begin forwarded message:\n>\n> From: Shop <s@example.com>\n>\n> Thanks."
    reply = f"Thanks.\n\nOn Mon, Alice wrote:\n> {MARKER_LINE}\n> From: Shop\n>\n> Old."

    split = segment_text_conversation(apple, split_forwards=True)
    assert [zone.kind for zone in split.zones] == [
        ZoneKind.BODY,
        ZoneKind.FORWARD_HEADER,
        ZoneKind.FORWARDED_BODY,
    ]
    assert split.zones[2].content == "From: Shop <s@example.com>\n\nThanks."
    # Latest mode keeps its previous handling of quoted markers.
    assert not any(
        zone.kind is ZoneKind.FORWARD_HEADER for zone in segment_text_conversation(apple).zones
    )
    # A reply that quotes a forward stays reply history.
    assert not any(
        zone.kind is ZoneKind.FORWARD_HEADER
        for zone in segment_text_conversation(reply, split_forwards=True).zones
    )


# --- End-to-end table rows ---------------------------------------------------


def test_gmail_no_signal_wrapper_kept_in_both_modes(tmp_path: Path) -> None:
    _, latest = _body("gmail_quote.eml", tmp_path, thread_mode="latest")
    front, structured = _body("gmail_quote.eml", tmp_path, thread_mode="structured")

    assert "Latest response" in latest
    assert "On prior mail wrote" in latest
    assert "thread_messages:" not in front
    assert "## Earlier message" not in structured
    assert latest == structured


def test_gmail_quote_wrapping_body_is_kept_as_body(tmp_path: Path) -> None:
    for mode in ("latest", "structured"):
        front, body = _body("gmail_quote_body_wrapper.eml", tmp_path, thread_mode=mode)
        _positions(body, ["Heather,", "Thank you for applying", "WRAPPED BODY"])
        assert "thread_messages" not in front
        assert "## " not in body


def test_gmail_body_wrapper_still_yields_nested_reply_quote() -> None:
    reply = (
        '<div class="gmail_quote"><div class="gmail_attr">On Mon, Bob wrote:<br></div>'
        '<blockquote class="gmail_quote">Old.</blockquote></div>'
    )
    html = (
        '<div>Hi,</div><div class="gmail_quote gmail_quote_container">'
        f"<div>{'Long wrapped body text. ' * 10}</div>{reply}</div>"
    )
    result = segment_html_conversation(html)
    assert [zone.kind for zone in result.zones] == [ZoneKind.BODY, ZoneKind.QUOTED]
    assert "Long wrapped body text." in result.zones[0].content
    assert "Old." in result.zones[1].content


def test_owa_prefixed_gmail_forward(tmp_path: Path) -> None:
    _, latest = _body("owa_gmail_forward.eml", tmp_path)
    front, structured = _body("owa_gmail_forward.eml", tmp_path, thread_mode="structured")

    _positions(latest, ["See the Gmail forward below.", MARKER_LINE, "OWA PREFIXED FORWARD BODY"])
    assert "thread_messages: 1" in front
    _positions(
        structured,
        [
            "See the Gmail forward below.",
            "## Forwarded from Dave <dave@example.com> (Wed, Mar 4, 2026 at 10:00 AM) — Budget",
            "OWA PREFIXED FORWARD BODY",
        ],
    )


def test_single_gmail_forward_latest_keeps_marker_headers_and_body(tmp_path: Path) -> None:
    front, body = _body("gmail_forward_single.eml", tmp_path)

    assert "thread_messages" not in front
    _positions(
        body,
        [
            "FYI, see the vendor note below.",
            MARKER_LINE,
            "Date: Thu, Mar 5, 2026 at 8:00 AM",
            "Subject: Vendor Note",
            "Please review the attached quote.",
        ],
    )


def test_single_gmail_forward_structured_has_one_section(tmp_path: Path) -> None:
    front, body = _body("gmail_forward_single.eml", tmp_path, thread_mode="structured")

    assert "thread_messages: 1" in front
    assert "Forwarded message ---" not in body
    assert body.count("## ") == 1
    # Emphasis from <strong class="gmail_sendername"> is not carried into the
    # heading; To stays in the section content.
    assert (
        "## Forwarded from Vendor <vendor@example.net> "
        "(Thu, Mar 5, 2026 at 8:00 AM) — Vendor Note\n\n"
        "To: Alice <alice@example.com>  \n\nPlease review the attached quote."
    ) in body
    _positions(body, ["FYI, see the vendor note below.", "## Forwarded from"])


def test_real_gmail_sender_markup_gives_clean_heading(tmp_path: Path) -> None:
    _, body = _body("gmail_forward_body_headers.eml", tmp_path, thread_mode="structured")

    assert (
        "## Forwarded from Dave <dave@example.com> (Wed, Mar 4, 2026 at 10:00 AM) — Budget"
    ) in body
    assert "**Dave**" not in body.split("\n\n", 2)[1]


def test_forward_body_header_lines_and_recipients_are_kept(tmp_path: Path) -> None:
    _, body = _body("gmail_forward_body_headers.eml", tmp_path, thread_mode="structured")

    section = body.split("## Forwarded from Dave", 1)[1]
    _positions(
        section,
        [
            "To: <alice@example.com>",
            "Cc: Carol <carol@example.com>",
            "To: All staff",
            "Date: Friday is a holiday",
            "From: HR",
            "Office closed.",
        ],
    )
    assert "Subject: Budget" not in section
    assert "Date: Wed, Mar 4" not in section


@pytest.mark.parametrize(
    ("name", "heading", "kept"),
    [
        (
            "gmail_forward_empty_body.eml",
            "## Forwarded from Dave <dave@example.com> (Wed, Mar 4, 2026 at 10:00 AM) — Budget",
            ["To: <alice@example.com>", "Cc: Carol <carol@example.com>"],
        ),
        (
            "plain_forward_empty_body.eml",
            "## Forwarded from Dave <dave@example.com> (Wed, Mar 4, 2026) — Invoice",
            ["To: alice@example.com", "Cc: Carol <carol@example.com>"],
        ),
    ],
)
def test_empty_body_forward_keeps_heading_and_headers(
    name: str, heading: str, kept: list[str], tmp_path: Path
) -> None:
    front, body = _body(name, tmp_path, thread_mode="structured")

    assert "thread_messages: 1" in front
    _positions(body, [heading, *kept])


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        (
            "forwarded.eml",
            ["From: Vendor <vendor@example.net>", "Date: Thu, Mar 5, 2026 at 8:00 AM", "Subject: Vendor Note"],
        ),
        (
            "gmail_forward_body_headers.eml",
            ["From: **Dave** <<dave@example.com>>", "Date: Wed, Mar 4, 2026 at 10:00 AM", "Subject: Budget"],
        ),
    ],
)
def test_pipeline_zones_keep_forwarded_header_text(name: str, expected: list[str]) -> None:
    *_, threaded = _build_pipeline_snapshot(
        FIXTURES / name, ConvertOptions(dry_run=True, thread_mode=ThreadMode.STRUCTURED)
    )
    forwarded = [zone for zone in threaded.zones if zone.kind is ZoneKind.FORWARDED_BODY]

    assert len(forwarded) == 1
    text = forwarded[0].content.replace("\r\n", "\n")
    _positions(text, expected)
    # A forward never carries the author key of a quoted zone.
    assert forwarded[0].metadata.get("attribution_from") is None


def test_french_gmail_forward_detected_structurally(tmp_path: Path) -> None:
    _, latest = _body("gmail_forward_french.eml", tmp_path)
    front, structured = _body("gmail_forward_french.eml", tmp_path, thread_mode="structured")

    _positions(latest, ["Pour info.", MARKER_LINE, "De : **Expéditeur**", "Le programme du stage est joint."])
    assert "thread_messages: 1" in front
    assert "Forwarded message ---" not in structured
    # The localized From label ("De :") is parsed into the heading.
    assert "De :" not in structured
    _positions(
        structured,
        ["Pour info.",
         "## Forwarded from Expéditeur <sender@example.fr> (jeu. 5 mars 2026 à 08:00) — Stage",
         "To: Alice", "Le programme du stage est joint."],
    )


@pytest.mark.parametrize(
    ("name", "needles"),
    [
        (
            "thunderbird_forward.eml",
            ["Minutes attached below.", "-------- Forwarded Message --------", "Erin", "Minutes from the Wednesday"],
        ),
        (
            "apple_mail_forward.eml",
            ["See below.", "Begin forwarded message:", "Shop", "Thank you for your order."],
        ),
    ],
)
def test_thunderbird_and_apple_forwards_kept_in_latest(
    name: str, needles: list[str], tmp_path: Path
) -> None:
    _, body = _body(name, tmp_path)
    _positions(body, needles)


@pytest.mark.parametrize(
    ("name", "header", "last_line"),
    [
        ("thunderbird_forward.eml", "## Forwarded message", "Minutes from the Wednesday meeting."),
        ("apple_mail_forward.eml", "## Forwarded from Shop <shop@example.com> — Receipt",
         "Thank you for your order."),
    ],
)
def test_thunderbird_and_apple_forwards_sectioned_in_structured(
    name: str, header: str, last_line: str, tmp_path: Path
) -> None:
    front, body = _body(name, tmp_path, thread_mode="structured")

    assert "thread_messages: 1" in front
    assert header in body
    assert body.strip().splitlines()[-1] == last_line


@pytest.mark.parametrize("name", ["gmail_forwards_sequential.eml", "gmail_forwards_nested.eml"])
def test_multiple_gmail_forwards_latest_keeps_all_in_document_order(name: str, tmp_path: Path) -> None:
    _, body = _body(name, tmp_path)

    assert body.count(MARKER_LINE) == 3
    _positions(
        body,
        [
            "Person One",
            "Body from person one.",
            "Person Two",
            "Body from person two.",
            "Person Three",
            "Body from person three.",
        ],
    )


@pytest.mark.parametrize("name", ["gmail_forwards_sequential.eml", "gmail_forwards_nested.eml"])
@pytest.mark.parametrize("order", list(ThreadOrder))
def test_multiple_gmail_forwards_structured_one_section_each_in_document_order(
    name: str, order: ThreadOrder, tmp_path: Path
) -> None:
    front, body = _body(name, tmp_path, thread_mode="structured", thread_order=order)

    assert "thread_messages: 3" in front
    assert "Forwarded message" not in body
    assert body.count("## Forwarded from ") == 3
    _positions(
        body,
        [
            "## Forwarded from Person One",
            "Body from person one.",
            "## Forwarded from Person Two",
            "Body from person two.",
            "## Forwarded from Person Three",
            "Body from person three.",
        ],
    )
    # Every section ends with its own body, never a stranded marker.
    for section in body.split("## ")[1:]:
        assert section.strip().splitlines()[-1].startswith("Body from person")


def test_forward_containing_reply_quote_keeps_inner_reply(tmp_path: Path) -> None:
    _, latest = _body("gmail_forward_with_reply_quote.eml", tmp_path)
    front, structured = _body("gmail_forward_with_reply_quote.eml", tmp_path, thread_mode="structured")

    for body in (latest, structured):
        _positions(body, ["Dave approves the budget.", "Carol asks about the budget."])
    assert "thread_messages: 1" in front
    section = structured.split("## Forwarded from Dave", 1)[1]
    assert "Carol asks about the budget." in section


def test_plain_text_multiple_markers(tmp_path: Path) -> None:
    front_latest, latest = _body("plain_forwards_multiple.eml", tmp_path)
    front, structured = _body("plain_forwards_multiple.eml", tmp_path, thread_mode="structured")

    assert "thread_messages" not in front_latest
    _positions(latest, ["Body from person one.", "Body from person two.", "Body from person three."])
    assert "thread_messages: 3" in front
    assert "Forwarded message" not in structured
    assert "Begin forwarded message" not in structured
    _positions(
        structured,
        [
            "Digest of notes below.",
            "## Forwarded from Person One <one@example.com> (Mon, Mar 2, 2026 at 9:00 AM) — Note one",
            "## Forwarded from Person Two",
            "## Forwarded from Person Three <three@example.com> (March 4, 2026 at 9:00:00 AM EST)",
        ],
    )


# --- Issue #193 edge cases ----------------------------------------------------


def test_plain_quoted_apple_forward_kept_in_latest(tmp_path: Path) -> None:
    _, latest = _body("plain_apple_forward_quoted.eml", tmp_path)
    front, structured = _body("plain_apple_forward_quoted.eml", tmp_path, thread_mode="structured")

    _positions(
        latest,
        ["See below.", "Begin forwarded message:", "From: Shop <shop@example.com>",
         "To: alice@example.com", "SHOP RECEIPT BODY"],
    )
    # The forward is unquoted one level, like its structured section.
    assert "&gt; " not in latest
    assert "thread_messages: 1" in front
    _positions(
        structured,
        ["See below.",
         "## Forwarded from Shop <shop@example.com> (March 4, 2026 at 9:00:00 AM EST) — Receipt",
         "SHOP RECEIPT BODY"],
    )


def test_plain_quoted_forward_under_reply_attribution_stays_reply_history() -> None:
    reply = (
        "Thanks.\n\nOn Mon, Mar 2, 2026 at 9:00 AM Bob <b@example.com> wrote:\n"
        "> Begin forwarded message:\n>\n> From: Shop <s@example.com>\n>\n> Old."
    )
    zones = segment_text_conversation(reply, quoted_forwards=True).zones
    assert not any(zone.kind is ZoneKind.FORWARD_HEADER for zone in zones)
    assert [zone.content for zone in zones if zone.kind is ZoneKind.BODY] == ["Thanks."]


def test_signature_in_forward_does_not_remove_later_forward(tmp_path: Path) -> None:
    name = "plain_forward_signature_then_forward.eml"
    _, latest = _body(name, tmp_path, strip_signatures=True)
    front, structured = _body(name, tmp_path, thread_mode="structured", strip_signatures=True)

    _positions(latest, ["Two notes below.", "Body from person one.", "From: Person Two", "Body from person two."])
    assert "signature line" not in latest
    assert "thread_messages: 2" in front
    _positions(
        structured,
        ["## Forwarded from Person One <one@example.com> — Note one", "Body from person one.",
         "## Forwarded from Person Two <two@example.com> — Note two", "Body from person two."],
    )
    assert "signature line" not in structured


def test_legacy_gmail_forward_with_leading_br_is_forward(tmp_path: Path) -> None:
    html = (
        f'<div>Note.</div><div class="gmail_quote"><br>{MARKER_LINE}<br>'
        "From: Bob<br><div>Body.</div></div>"
    )
    assert _kinds(html) == [ZoneKind.BODY, ZoneKind.FORWARDED_BODY]

    _, latest = _body("gmail_forward_legacy_leading_br.eml", tmp_path)
    front, structured = _body("gmail_forward_legacy_leading_br.eml", tmp_path, thread_mode="structured")
    _positions(latest, ["Old-style forward below.", "Forwarded message", "Dave", "LEGACY FORWARDED BODY"])
    assert "thread_messages: 1" in front
    _positions(
        structured,
        ["Old-style forward below.",
         "## Forwarded from Dave <dave@example.com> (Wed, Mar 4, 2026 at 10:00 AM) — Budget",
         "LEGACY FORWARDED BODY"],
    )


def test_nested_apple_plain_forwards_get_own_sections(tmp_path: Path) -> None:
    _, latest = _body("plain_apple_forwards_nested.eml", tmp_path)
    front, structured = _body("plain_apple_forwards_nested.eml", tmp_path, thread_mode="structured")

    _positions(latest, ["Plan thread below.", "BOB OUTER FORWARD BODY", "CAROL INNER FORWARD BODY"])
    assert "thread_messages: 2" in front
    assert "Begin forwarded message" not in structured
    assert not any(line.startswith("&gt;") for line in structured.splitlines())
    _positions(
        structured,
        ["Plan thread below.",
         "## Forwarded from Bob <bob@example.com> (March 4, 2026 at 9:00:00 AM EST) — Fwd: Plan",
         "BOB OUTER FORWARD BODY",
         "## Forwarded from Carol <carol@example.com> (March 3, 2026 at 9:00:00 AM EST) — Plan",
         "CAROL INNER FORWARD BODY"],
    )


def test_original_message_reply_has_no_separator_only_section(tmp_path: Path) -> None:
    front, structured = _body("plain_outlook_original_message_reply.eml", tmp_path, thread_mode="structured")

    assert "thread_messages: 1" in front
    assert "Original Message" not in structured
    assert "## Earlier message" not in structured
    assert structured.count("OLD REPLY HISTORY LINE") == 1
    _positions(
        structured,
        ["Thanks, see you then.", "## From Bob <bob@example.com>", "OLD REPLY HISTORY LINE"],
    )


# --- Localized forwarded-header labels (issue #193) ---------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("De : **Expéditeur** <s@example.fr>\nDate: jeu.\nSubject: Stage\n\nBody",
         {"from": "Expéditeur <s@example.fr>", "date": "jeu.", "subject": "Stage"}),
        ("De : Claire\nObjet : Plan\n\nBody", {"from": "Claire", "subject": "Plan"}),
        ("Von: Bob\nGesendet: Mittwoch\nAn: Alice\nBetreff: Plan\n\nText",
         {"from": "Bob", "date": "Mittwoch", "subject": "Plan"}),
        ("Mittente: Gino\nData: mer\nOggetto: Piano\nA: Alice\n\nTesto",
         {"from": "Gino", "date": "mer", "subject": "Piano"}),
        ("De: Ana\nFecha: miércoles\nAsunto: Plan\nPara: Alice\n\nTexto",
         {"from": "Ana", "date": "miércoles", "subject": "Plan"}),
        ("De: João\nEnviado: quarta\nAssunto: Plano\nPara: Alice\n\nTexto",
         {"from": "João", "date": "quarta", "subject": "Plano"}),
        ("发件人：Wei\n日期：2026年3月4日\n主题：报告\n收件人：Alice\n\n正文",
         {"from": "Wei", "date": "2026年3月4日", "subject": "报告"}),
        ("差出人: Kenji\n送信日時: 2026年3月4日\n宛先: Alice\n件名: 予定\n\n本文",
         {"from": "Kenji", "date": "2026年3月4日", "subject": "予定"}),
    ],
)
def test_localized_forward_header_labels_parse(text: str, expected: dict[str, str]) -> None:
    parsed = parse_forward_headers(text)
    assert parsed is not None
    fields, rest = parsed
    assert fields == expected
    # To/Cc lines stay in the forwarded content.
    for line in text.split("\n\n", 1)[0].splitlines():
        if line.split(":")[0].split("：")[0].strip() in {"An", "A", "Para", "收件人", "宛先"}:
            assert line in rest


@pytest.mark.parametrize(
    ("name", "heading", "kept", "body"),
    [
        ("plain_thunderbird_forward_french.eml",
         "## Forwarded from Claire <claire@example.fr> (mer. 4 mars 2026 09:00:00 +0100) — Planning",
         "Copie à :", "THUNDERBIRD FRENCH BODY"),
        ("plain_apple_forward_dutch.eml",
         "## Forwarded from Daan <daan@example.nl> (4 maart 2026 om 09:00:00 CET) — Rooster",
         "Aan: alice@example.com", "APPLE DUTCH BODY"),
        ("plain_apple_forward_japanese.eml",
         "## Forwarded from Kenji <kenji@example.jp> (2026年3月4日 9:00:00 JST) — Schedule",
         "宛先: alice@example.com", "APPLE JAPANESE BODY"),
        ("plain_gmail_forward_chinese.eml",
         "## Forwarded from Wei <wei@example.cn> (2026年3月4日周三 09:00) — Report",
         "To: <alice@example.com>", "GMAIL CHINESE BODY"),
    ],
)
def test_localized_plain_forwards_get_parsed_headings(
    name: str, heading: str, kept: str, body: str, tmp_path: Path
) -> None:
    _, latest = _body(name, tmp_path)
    front, structured = _body(name, tmp_path, thread_mode="structured")

    assert body in latest
    assert "thread_messages: 1" in front
    assert "## Forwarded message" not in structured
    _positions(structured, [heading, kept, body])


# Synthetic Apple fixtures use exact labels from the local macOS MailCore
# string table. The HTML shape follows the existing English Apple fixture;
# no Chinese Apple Mail capture is available.
@pytest.mark.parametrize(
    ("name", "marker", "heading", "retained"),
    [
        (
            "plain_apple_forward_zh_cn_i193.eml", "下面是被转发的邮件：",
            "## Forwarded from Bob <bob@example.cn> — 计划", "reply@example.cn",
        ),
        (
            "plain_apple_forward_zh_tw_i193.eml", "開始轉寄郵件：",
            "## Forwarded from Bob <bob@example.tw> — 規劃", "reply@example.tw",
        ),
        (
            "html_apple_forward_zh_cn_i193.eml", "下面是被转发的邮件：",
            "## Forwarded from Bob <bob@example.cn> — 计划", "audit@example.cn",
        ),
        (
            "html_apple_forward_zh_tw_i193.eml", "開始轉寄郵件：",
            "## Forwarded from Bob <bob@example.tw> — 規劃", "audit@example.tw",
        ),
    ],
)
def test_chinese_apple_forwards_get_parsed_headings_in_both_modes(
    name: str, marker: str, heading: str, retained: str, tmp_path: Path,
) -> None:
    _, latest = _body(name, tmp_path)
    front, structured = _body(name, tmp_path, thread_mode="structured")

    assert marker in latest
    assert "CHINESE_APPLE_FORWARD_BODY" in latest
    assert "thread_messages: 1" in front
    assert "## Forwarded message" not in structured
    _positions(structured, [heading, retained, "CHINESE_APPLE_FORWARD_BODY"])


# Synthetic zh-CN Outlook labels follow the independent examples summarized
# in the #193 research report (mail-parser-reply and Microsoft Q&A sources).
@pytest.mark.parametrize("thread_mode", ["latest", "structured"])
def test_paired_zh_cn_outlook_reply_and_true_forward_convert(
    thread_mode: str, tmp_path: Path,
) -> None:
    _, reply = _body("plain_outlook_zh_cn_reply_i193.eml", tmp_path, thread_mode=thread_mode)
    front, forward = _body(
        "plain_outlook_zh_cn_forward_i193.eml", tmp_path, thread_mode=thread_mode,
    )

    assert "AUTHORED_PAYLOAD" in reply
    assert ("OLD_REPLY_PAYLOAD" in reply) == (thread_mode == "structured")
    assert "## Forwarded" not in reply
    assert "AUTHORED_PAYLOAD" in forward
    assert "FORWARDED_PAYLOAD" in forward
    if thread_mode == "structured":
        assert "thread_messages: 1" in front
        assert "## Forwarded from Bob <bob@example.cn>" in forward
        assert "## Forwarded message" not in forward


def test_zh_cn_outlook_history_accepts_fullwidth_colons() -> None:
    fixture = (FIXTURES / "plain_outlook_zh_cn_reply_i193.eml").read_text(encoding="utf-8")
    text = fixture.split("\n\n", 1)[1]
    for label in ("发件人", "发送时间", "收件人", "抄送", "主题"):
        text = text.replace(f"{label}:", f"{label}：")

    zones = segment_text_conversation(text).zones

    assert [zone.kind for zone in zones] == [ZoneKind.BODY, ZoneKind.QUOTED]
    assert zones[0].content == "AUTHORED_PAYLOAD"
    assert "OLD_REPLY_PAYLOAD" in zones[1].content


def test_chinese_header_labels_mid_sentence_are_not_headers() -> None:
    prose_lines = [
        f"正文中提到{label}: 值，但这一行不是邮件头。"
        for label in ("发件人", "发送时间", "收件人", "主题", "抄送")
    ]
    text = f"AUTHORED_PAYLOAD\n\n{'_' * 32}\n" + "\n".join(prose_lines)
    zones = segment_text_conversation(text).zones

    assert len(zones) == 1
    assert zones[0].kind is ZoneKind.BODY
    assert zones[0].content == text
    assert parse_forward_headers("普通正文提到了主题和发件人: Bob，但不是邮件头。") is None


def test_fullwidth_colon_header_line_follows_separator() -> None:
    text = f"FYI\n\n{MARKER_LINE}\n发件人： Wei <wei@example.cn>\nSubject: Report\n\nBody"
    zones = segment_text_conversation(text).zones
    assert [zone.kind for zone in zones] == [
        ZoneKind.BODY, ZoneKind.FORWARD_HEADER, ZoneKind.FORWARDED_BODY,
    ]


# --- Section cap and cleanup boundaries (issue #193) --------------------------


def _inline(content: str, tmp_path: Path, *, html: bool = False, **options: object) -> tuple[str, str]:
    message = EmailMessage()
    message["From"] = "Alice <alice@example.com>"
    message["To"] = "Bob <bob@example.com>"
    message["Subject"] = "Fwd: Inline"
    message["Date"] = "Mon, 28 Sep 2026 10:00:00 +0000"
    message.set_content(content, subtype="html" if html else "plain")
    name = "-".join(f"{key}-{value}" for key, value in sorted(options.items())) or "default"
    source = tmp_path / f"{name}.eml"
    source.write_bytes(bytes(message))
    output = tmp_path / f"{name}.md"
    result = convert(source, output=output, options=ConvertOptions(**options))
    assert result.success, result.error
    _, front_matter, body = output.read_text(encoding="utf-8").split("---\n", 2)
    return front_matter, body


def test_sibling_nested_plain_forwards_respect_section_cap(tmp_path: Path) -> None:
    text = "FYI\n> Begin forwarded message:\n> From: Outer\n>\n> OUTER\n"
    for index in range(70):
        text += (
            f"> Note {index}.\n"
            ">> Begin forwarded message:\n"
            f">> From: Inner {index}\n"
            f">>\n>> PAYLOAD {index}\n"
        )
    front, structured = _inline(text, tmp_path, thread_mode="structured")

    assert "thread_messages: 64" in front
    assert structured.count("## Forwarded") == 64
    _positions(structured, ["OUTER", *(f"PAYLOAD {index}\n" for index in range(70))])


def _deep_apple_chain(depth: int, filler_lines: int) -> str:
    """Apple Mail plain-text forwards nested ``depth`` levels, one ``>`` per level."""
    text = "FYI\n"
    for level in range(1, depth + 1):
        quote = ">" * level
        text += (
            f"{quote} Begin forwarded message:\n{quote} From: Level {level}\n{quote}\n"
            f"{quote} PAYLOAD {level} END\n"
            + f"{quote} {'x' * 60}\n" * filler_lines
        )
    return text


def test_deep_nested_plain_forwards_split_in_linear_time() -> None:
    text = _deep_apple_chain(200, 100)  # about 3.3 MB

    zones, elapsed = reference_seconds(
        lambda: segment_text_conversation(text, split_forwards=True).zones
    )

    content = "\n".join(zone.content for zone in zones)
    assert all(content.count(f"PAYLOAD {level} END") == 1 for level in range(1, 201))
    assert elapsed < 2


def test_ordinary_nested_plain_forward_chain_splits_fully(tmp_path: Path) -> None:
    depth = 10
    text = _deep_apple_chain(depth, 30)  # about 2 KB per level, under the budget floor
    front, structured = _inline(text, tmp_path, thread_mode="structured")

    assert f"thread_messages: {depth}" in front
    assert "Begin forwarded message" not in structured
    _positions(
        structured,
        [needle
         for level in range(1, depth + 1)
         for needle in (f"## Forwarded from Level {level}", f"PAYLOAD {level} END")],
    )
    assert all(structured.count(f"PAYLOAD {level} END") == 1 for level in range(1, depth + 1))


def test_nested_split_scan_budget_keeps_every_payload_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Drop the floor so this small chain reaches the 4x-length budget, as a
    # multi-megabyte chain would.
    monkeypatch.setattr(text_conversation, "_NESTED_SCAN_BUDGET_FLOOR", 0)
    depth = 20
    front, structured = _inline(_deep_apple_chain(depth, 20), tmp_path, thread_mode="structured")

    sections = structured.count("## Forwarded from Level")
    # The scan budget stops the split before the depth or the section cap.
    assert 1 < sections < depth
    assert f"thread_messages: {sections}" in front
    _positions(
        structured,
        [*(f"## Forwarded from Level {level}" for level in range(1, sections + 1)),
         *(f"PAYLOAD {level} END" for level in range(sections, depth + 1))],
    )
    assert all(structured.count(f"PAYLOAD {level} END") == 1 for level in range(1, depth + 1))
    # Forwards past the budget stay in the last section's text, in order.
    _positions(structured, [f"From: Level {level}" for level in range(sections + 1, depth + 1)])
    assert structured.count("Begin forwarded message:") == depth - sections


@pytest.mark.parametrize(
    ("text", "option"),
    [
        (
            "Hello.\n-- \nSignature\nBegin forwarded message:\nThis is prose, not a header.\n",
            "strip_signatures",
        ),
        (
            f"Hello.\nDisclaimer: Legal terms.\n{MARKER_LINE}\nThis is not a header.\n",
            "strip_disclaimers",
        ),
    ],
)
def test_cleanup_ignores_markers_without_header_lines(text: str, option: str, tmp_path: Path) -> None:
    _, body = _inline(text, tmp_path, **{option: True})

    assert body.strip() == "Hello."


def test_cleanup_keeps_nested_forward_after_colon_signature_line(tmp_path: Path) -> None:
    html = (
        "<div>FYI.</div>\n"
        '<div class="gmail_quote">\n<div class="gmail_attr">\n'
        f"{MARKER_LINE}<br>From: Bob<br>\n</div>\n"
        "<div>OUTER BODY<br>-- <br>Contact:</div>\n"
        "<blockquote>\nBegin forwarded message:<br>\nFrom: Carol<br><br>\nKEEP INNER FORWARD.\n</blockquote>\n"
        "</div>"
    )
    for mode in ("latest", "structured"):
        _, body = _inline(html, tmp_path, html=True, thread_mode=mode, strip_signatures=True)

        _positions(body, ["FYI.", "OUTER BODY", "From: Carol", "KEEP INNER FORWARD."])
        assert "Contact:" not in body


@pytest.mark.parametrize(
    "options",
    [{}, {"strip_signatures": True, "strip_disclaimers": True}],
    ids=["no-cleanup", "cleanup"],
)
def test_many_forward_markers_convert_in_linear_time(options: dict[str, bool], tmp_path: Path) -> None:
    html = (
        '<div>FYI.</div><div class="gmail_quote">'
        '<div class="gmail_attr">'
        f"{MARKER_LINE}<br>From: Outer<br>"
        "</div><div>"
        + f"{MARKER_LINE}<br>From: Bob<br><br>PAYLOAD<br>" * 8000
        + "</div></div>"
    )

    (_, body), elapsed = reference_seconds(
        lambda: _inline(html, tmp_path, html=True, **options)
    )

    assert body.count("PAYLOAD") == 8000
    assert elapsed < 2


def test_cleanup_boundaries_scale_linearly() -> None:
    content = "FYI.\n\n" + f"{MARKER_LINE}\n\nFrom: Bob\n\nPAYLOAD\n-- \nSig\n\n" * 16000
    zone = ConversationZone(kind=ZoneKind.FORWARDED_BODY, content=content, source_kind="plain")

    cleaned, elapsed = reference_seconds(
        lambda: cleanup_zones([zone], ConvertOptions(strip_signatures=True))
    )

    assert cleaned[0].content.count("PAYLOAD") == 16000
    assert "Sig" not in cleaned[0].content
    assert elapsed < 2


# --- Byte identity for output that must not change ---------------------------


# Option sets the goldens were captured with (keys end in the preset name).
_PRESETS: dict[str, dict[str, bool]] = {
    "none": {"strip_signatures": False, "strip_tracking_pixels": False, "strip_signature_images": False},
    "default": {"strip_signatures": True, "strip_tracking_pixels": True, "strip_signature_images": True},
    "clean": {
        "strip_signatures": True,
        "strip_tracking_pixels": True,
        "strip_signature_images": True,
        "strip_disclaimers": True,
        "strip_quoted_headers": True,
    },
    "embed": {
        "strip_signatures": False,
        "strip_tracking_pixels": False,
        "strip_signature_images": False,
        "embed_inline_images": True,
    },
}
_GOLDEN = json.loads((FIXTURES / "pre_forward_fix_golden.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("key", sorted(_GOLDEN))
def test_output_that_must_not_change_is_byte_identical(key: str, tmp_path: Path) -> None:
    """Goldens were captured from main before forward handling changed.

    The gmail_quote fixture was updated for #233: no positive evidence means
    current body. The multilingual_thread entries were updated for #365: its
    German and French attribution lines now split the reply history. The
    structured generic_html_thread, gmail_reply_with_forward and
    mixed_attribution_thread entries were updated for #373: an empty quoted
    line now stays a blank line between quoted paragraphs. Apple Mail HTML
    in latest mode retains the original Markdown hard breaks (#373).
    The calendar_invite entries gained the ``calendar_events`` front matter
    when calendar parts got their own parser; their bodies did not change.
    Safe plain-text autolinks such as ``<a@example.com>`` were
    later unescaped from ``&lt;...&gt;``; that was the only change to the
    other entries' bytes. The ``apple_mail_forward.eml`` latest-mode entries
    were updated when Apple Mail ``<blockquote type="cite">`` forwards gained
    native HTML segmentation (removing outer ``> `` quoting from the forwarded
    content).

    Covers every fixture without a forward (including reply markup that must
    not be mistaken for a forward, and separators inside reply history or
    prose), a reply quote that contains a forward, and latest-mode output for
    plain-text, Thunderbird and Apple Mail forwards, across option presets.
    """
    name, mode, order, preset = key.split("|")
    output = tmp_path / "out.md"
    result = convert(
        FIXTURES / name,
        output=output,
        options=ConvertOptions(
            thread_mode=ThreadMode(mode), thread_order=ThreadOrder(order), **_PRESETS[preset]
        ),
    )
    assert result.success, result.error
    assert output.read_text(encoding="utf-8") == _GOLDEN[key]


@pytest.mark.parametrize("date_label,to_label", [
    ("Enviado el", "Para"),
    ("寄件日期", "收件者"),
    ("寄件日期", "至"),
])
@pytest.mark.parametrize("colon", [":", "："])
def test_missing_forward_date_and_recipient_labels_continue_header_block(
    date_label: str, to_label: str, colon: str,
) -> None:
    recipient = f"{to_label}{colon} Alice <alice@example.com>"
    text = f"From: Bob\n{date_label}{colon} Wednesday\n{recipient}\nSubject: Plan\n\nBODY"
    parsed = parse_forward_headers(text, markdown=False)
    assert parsed is not None
    fields, rest = parsed
    assert fields == {"from": "Bob", "date": "Wednesday", "subject": "Plan"}
    assert rest == f"{recipient}\n\nBODY"


def test_korean_cc_label_continues_forward_header_block() -> None:
    text = "From: Bob\n참조: Eve\nSubject: Plan\n\nBODY"
    parsed = parse_forward_headers(text, markdown=False)
    assert parsed == ({"from": "Bob", "subject": "Plan"}, "참조: Eve\n\nBODY")


@pytest.mark.parametrize("line", ["至今仍保留正文", "至 Alice", "至今: ordinary prose"])
def test_single_character_forward_label_requires_complete_header_label(line: str) -> None:
    text = f"From: Bob\n{line}\nSubject: authored body text\n\nBODY"
    parsed = parse_forward_headers(text, markdown=False)
    assert parsed == ({"from": "Bob"}, f"{line}\nSubject: authored body text\n\nBODY")
    assert parse_forward_headers(f"{line}\nSubject: text\n\nBODY", markdown=False) is None


_REFERENCE_HARD_BREAK_RE = re.compile(r"(?:\s|\\)+$")
_REFERENCE_EMPHASIS_RE = re.compile(r"(?<![\w*])(\*\*|__)(?=\S)(.+?)(?<=\S)\1(?![\w*])")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("**Dave** <dave@example.com>", "Dave <dave@example.com>"),
        ("__Budget__", "Budget"),
        ("**Q3** and __Q4__ plans", "Q3 and Q4 plans"),
        ("deploy__prod **now", "deploy__prod **now"),
        ("**a **b** c**", "a **b c**"),
        ("***x***", "*x*"),
        ("** x**", "** x**"),
        ("**x\ny**", "**x\ny**"),
        (" **a" * 50_000 + "**", " a" + " **a" * 49_999),
    ],
)
def test_unwrap_emphasis_examples(value: str, expected: str) -> None:
    assert _unwrap_emphasis(value) == expected
    assert _REFERENCE_EMPHASIS_RE.sub(r"\2", value) == expected


def test_unwrap_emphasis_matches_reference_pattern_on_generated_corpus() -> None:
    tokens = [
        "**", "__", "*", "_", "***", " ", "a", "é", "1", "\n", "\t", "\r", "\u00a0", "\u2028",
        "x y", "<", ">", ":", "**a", "a**", "__b", "b__",
    ]
    rng = random.Random(372)
    for _ in range(20_000):
        value = "".join(rng.choice(tokens) for _ in range(rng.randint(0, 16)))
        assert _unwrap_emphasis(value) == _REFERENCE_EMPHASIS_RE.sub(r"\2", value), repr(value)


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("From: A <a@example.com>  ", "From: A <a@example.com>"),
        ("From: A <a@example.com>\\", "From: A <a@example.com>"),
        ("Subject: a \\ b  \\\n", "Subject: a \\ b"),
        ("Subject: a" + " " * 1000 + "b", "Subject: a" + " " * 1000 + "b"),
        ("  \\  ", ""),
    ],
)
def test_hard_break_strip_examples(line: str, expected: str) -> None:
    assert _HARD_BREAK_RE.sub("", line) == expected
    assert _REFERENCE_HARD_BREAK_RE.sub("", line) == expected


def test_hard_break_strip_matches_reference_pattern_on_generated_corpus() -> None:
    tokens = [" ", "\t", "\n", "\r", "\\", "a", "x y", "\u00a0", "\u2028", "\x1c", "-", "\\\n"]
    rng = random.Random(372)
    for _ in range(20_000):
        line = "".join(rng.choice(tokens) for _ in range(rng.randint(0, 14)))
        assert _HARD_BREAK_RE.sub("", line) == _REFERENCE_HARD_BREAK_RE.sub("", line), repr(line)


def test_bold_forward_header_values_unwrap_in_structured_heading(tmp_path: Path) -> None:
    message = EmailMessage()
    message["From"] = "me@example.com"
    message["Subject"] = "Fwd: budget"
    message.set_content(
        "<p>FYI</p><div>---------- Forwarded message ---------<br>"
        "<b>From:</b> <b>Dave</b> &lt;dave@example.com&gt;<br>"
        "<b>Subject:</b> <b>Budget</b> review<br><br>Numbers attached.</div>",
        subtype="html",
    )
    source = tmp_path / "fwd.eml"
    source.write_bytes(bytes(message))
    output = tmp_path / "out.md"
    result = convert(source, output=output, options=ConvertOptions(thread_mode="structured"))
    assert result.success, result.error
    rendered = output.read_text(encoding="utf-8")
    assert "## Forwarded from Dave <dave@example.com> — Budget review" in rendered, rendered
