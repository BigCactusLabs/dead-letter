"""Reply headers that carry no "wrote" keyword or no separator line.

Webmail attributions that end in the quoted sender's address (``<date> от
Name <address>:``, ``<date>, <time>, "Name" <address>:``) and bold Outlook or
Windows Mail header blocks without a separator line. Fixtures are synthetic.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from dead_letter.core import convert
from dead_letter.core.render import render_markdown
from dead_letter.core.text_conversation import parse_email_replies
from dead_letter.core.threads import build_zones
from dead_letter.core.types import ConvertOptions, ParsedEmail, ThreadMode, ZoneKind

MODES = [ThreadMode.LATEST, ThreadMode.STRUCTURED]

AUTHORED_HTML = "<p>Short PX-71 answer.</p><p>Regards,<br>Nadia</p>"
AUTHORED = "Short PX-71 answer.\n\nRegards,  \nNadia"
QUOTED_HTML = "<div>Earlier PX-70 question?</div><div>Ivan</div>"

# Attribution markup as webmail clients write it before a bare <blockquote>.
ADDRESSED_HTML = {
    "date_from_address": (
        "<br><br>Tue, 05 Mar 2024 09:30:00 +0100 от Ivan Petrov "
        "&lt;ivan@example.test&gt;:<br>"
    ),
    "date_time_linked_address": (
        '<p>05.03.2024, 09:30, "Ivan Petrov" &lt;'
        '<a href="mailto:ivan@example.test">ivan@example.test</a>&gt;:</p>'
    ),
}

# Bold header blocks that open history without a separator line.
BOLD_BLOCKS = {
    "ru_windows_mail": (
        '<div><b>От:</b>&nbsp;<a href="mailto:ivan@example.test">Ivan Petrov</a><br>'
        "<b>Отправлено:</b>&nbsp;вторник, 5 марта 2024 г. 9:30<br>"
        '<b>Кому:</b>&nbsp;<a href="mailto:nadia@example.test">Nadia</a></div>'
    ),
    "de_outlook": (
        "<div><p><b>Von:</b> Ivan Petrov &lt;ivan@example.test&gt;<br>"
        "<b>Gesendet:</b> Dienstag, 5. März 2024 09:30<br>"
        "<b>An:</b> Nadia &lt;nadia@example.test&gt;<br>"
        "<b>Betreff:</b> PX-70</p></div>"
    ),
}


def _convert_html(tmp_path: Path, html: str, mode: ThreadMode) -> tuple[str, str]:
    return _convert(tmp_path, "html", f"<html><body>{html}</body></html>", mode)


def _convert_text(tmp_path: Path, text: str, mode: ThreadMode) -> tuple[str, str]:
    return _convert(tmp_path, "plain", text, mode)


def _convert(tmp_path: Path, subtype: str, content: str, mode: ThreadMode) -> tuple[str, str]:
    # One directory per call: a test may convert several messages.
    directory = Path(tempfile.mkdtemp(dir=tmp_path))
    source = directory / "message.eml"
    source.write_text(
        "From: Nadia <nadia@example.test>\n"
        "To: Ivan Petrov <ivan@example.test>\n"
        "Subject: PX-70\n"
        "Date: Tue, 05 Mar 2024 10:00:00 +0000\n"
        "MIME-Version: 1.0\n"
        f'Content-Type: text/{subtype}; charset="utf-8"\n'
        "Content-Transfer-Encoding: 8bit\n\n"
        f"{content}\n",
        encoding="utf-8",
    )
    output = directory / f"{mode.value}.md"
    result = convert(source, output=output, options=ConvertOptions(thread_mode=mode))
    assert result.success
    _, front_matter, body = output.read_text(encoding="utf-8").split("---\n", 2)
    return front_matter, body.strip()


def _render(text: str, mode: ThreadMode) -> tuple[list, str, dict]:
    opts = ConvertOptions(thread_mode=mode)
    threaded = build_zones(text, options=opts)
    parsed = ParsedEmail(
        source=Path("x.eml"), subject="s", sender="nadia@example.test", date=None,
        text_body=text, html_body=None, headers={}, attachments=[],
    )
    rendered = render_markdown(parsed, threaded, options=opts)
    return threaded.zones, rendered.body, rendered.front_matter


@pytest.mark.parametrize("name", sorted(ADDRESSED_HTML))
def test_addressed_attribution_before_a_blockquote_starts_history(
    name: str, tmp_path: Path
) -> None:
    html = f"{AUTHORED_HTML}{ADDRESSED_HTML[name]}<blockquote>{QUOTED_HTML}</blockquote>"

    front_matter, latest = _convert_html(tmp_path, html, ThreadMode.LATEST)
    assert latest == AUTHORED
    assert "thread_messages" not in front_matter

    front_matter, structured = _convert_html(tmp_path, html, ThreadMode.STRUCTURED)
    assert "thread_messages: 1\n" in front_matter
    body, _, section = structured.partition("\n\n## Earlier message\n\n")
    assert body == AUTHORED
    assert "ivan@example.test" in section
    assert section.endswith("Earlier PX-70 question?\n\nIvan")


def test_plain_text_addressed_attribution_is_one_reply_header() -> None:
    header = '05.03.2024, 09:30, "Ivan Petrov" <ivan@example.test>:'

    replies = parse_email_replies(f"Latest.\n\n{header}\n> Earlier.\n")

    assert [reply.headers for reply in replies] == ["", header]


@pytest.mark.parametrize("mode", MODES)
def test_inline_answers_stay_under_an_addressed_attribution(mode: ThreadMode) -> None:
    header = "Tue, 05 Mar 2024 09:30:00 +0100 от Ivan Petrov <ivan@example.test>:"
    text = (
        f"Answers inline:\n\n{header}\n"
        "> First PX-72 question?\n\nFirst PX-73 answer.\n\n"
        "> Second PX-74 question?\n\nSecond PX-75 answer.\n"
    )

    zones, body, front_matter = _render(text, mode)

    assert body == (
        f"Answers inline:\n\n{header}\n\n"
        "> First PX-72 question?\n\nFirst PX-73 answer.\n\n"
        "> Second PX-74 question?\n\nSecond PX-75 answer."
    )
    assert "thread_messages" not in front_matter
    assert [zone.kind for zone in zones] == [
        ZoneKind.BODY, ZoneKind.QUOTED, ZoneKind.BODY, ZoneKind.QUOTED, ZoneKind.BODY,
    ]


# Lines that look like an addressed attribution but miss one of its parts.
NOT_ADDRESSED = {
    "no_time": "Notes from Ivan Petrov &lt;ivan@example.test&gt;:",
    "address_not_last": "At 09:30 I asked &lt;ivan@example.test&gt; about this:",
    "no_angle_brackets": "At 09:30 ivan@example.test sent this:",
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", sorted(NOT_ADDRESSED))
def test_quote_under_an_unaddressed_line_stays_in_the_body(
    name: str, mode: ThreadMode, tmp_path: Path
) -> None:
    html = f"{AUTHORED_HTML}<p>{NOT_ADDRESSED[name]}</p><blockquote>{QUOTED_HTML}</blockquote>"

    front_matter, body = _convert_html(tmp_path, html, mode)

    assert "thread_messages" not in front_matter
    assert body.startswith(AUTHORED)
    assert "> Earlier PX-70 question?" in body


@pytest.mark.parametrize("mode", MODES)
def test_addressed_line_without_a_following_quote_stays_in_the_body(
    mode: ThreadMode, tmp_path: Path
) -> None:
    html = f"{AUTHORED_HTML}{ADDRESSED_HTML['date_time_linked_address']}{QUOTED_HTML}"

    front_matter, body = _convert_html(tmp_path, html, mode)

    assert "thread_messages" not in front_matter
    assert body.startswith(AUTHORED)
    assert body.endswith("Earlier PX-70 question?\n\nIvan")


# The Windows Mail block has no subject field, so the parser leaves it as text.
BOLD_BLOCK_HEADINGS = {
    "ru_windows_mail": "## Earlier message",
    "de_outlook": "## From Ivan Petrov <ivan@example.test> (Dienstag, 5. März 2024 09:30) — PX-70",
}


@pytest.mark.parametrize("name", sorted(BOLD_BLOCKS))
def test_bold_header_block_without_separator_starts_history(name: str, tmp_path: Path) -> None:
    html = f"{AUTHORED_HTML}{BOLD_BLOCKS[name]}{QUOTED_HTML}"

    front_matter, latest = _convert_html(tmp_path, html, ThreadMode.LATEST)
    assert latest == AUTHORED
    assert "thread_messages" not in front_matter

    front_matter, structured = _convert_html(tmp_path, html, ThreadMode.STRUCTURED)
    assert "thread_messages: 1\n" in front_matter
    body, _, section = structured.partition(f"\n\n{BOLD_BLOCK_HEADINGS[name]}\n\n")
    assert body == AUTHORED
    if name == "ru_windows_mail":
        assert "Ivan Petrov" in section
        assert section.endswith("Earlier PX-70 question?\n\nIvan")
    else:
        assert section == "Earlier PX-70 question?\n\nIvan"


# Bold label blocks that are not a From line followed by a Sent/Date line.
NOT_HEADER_BLOCKS = {
    "meeting_details": (
        '<div><b>Organizer:</b> <a href="mailto:ivan@example.test">Ivan Petrov</a><br>'
        "<b>When:</b> Tuesday, 5 March 2024 09:30</div>"
    ),
    "from_without_date": "<div><b>Von:</b> Berlin<br><b>Nach:</b> Paris, 5. März 09:30</div>",
    "date_before_from": (
        "<div><b>Gesendet:</b> Dienstag, 5. März 2024 09:30<br>"
        "<b>Von:</b> Ivan Petrov</div>"
    ),
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", sorted(NOT_HEADER_BLOCKS))
def test_other_bold_label_blocks_stay_in_the_body(
    name: str, mode: ThreadMode, tmp_path: Path
) -> None:
    html = f"{AUTHORED_HTML}{NOT_HEADER_BLOCKS[name]}{QUOTED_HTML}"

    front_matter, body = _convert_html(tmp_path, html, mode)

    assert "thread_messages" not in front_matter
    assert body.startswith(AUTHORED)
    assert body.endswith("Earlier PX-70 question?\n\nIvan")


@pytest.mark.parametrize("mode", MODES)
def test_unbolded_localized_header_lines_without_separator_stay_in_the_body(
    mode: ThreadMode,
) -> None:
    text = (
        "Short PX-71 answer.\n\n"
        "Von: Ivan Petrov <ivan@example.test>\n"
        "Gesendet: Dienstag, 5. März 2024 09:30\n\n"
        "Earlier PX-70 question?\n"
    )

    zones, _body, front_matter = _render(text, mode)

    assert [zone.kind for zone in zones] == [ZoneKind.BODY]
    assert "thread_messages" not in front_matter


HISTORY = "\n\n## Earlier message\n\n"
HEADER = '05.03.2024, 09:30, "Ivan Petrov" <ivan@example.test>:'
FORWARD_HTML = (
    "<div>See the forward below.</div><div>---------- Forwarded message ---------<br>"
    "From: Carol &lt;carol@example.test&gt;<br>Date: Mon, 4 Mar 2024 08:00<br>"
    "Subject: PX-69<br>To: Ivan &lt;ivan@example.test&gt;<br><br>Original PX-69 text.</div>"
)


def test_forward_under_a_bold_header_block_stays_history(tmp_path: Path) -> None:
    html = f"{AUTHORED_HTML}{BOLD_BLOCKS['de_outlook']}{FORWARD_HTML}"

    front_matter, latest = _convert_html(tmp_path, html, ThreadMode.LATEST)
    assert latest == AUTHORED
    assert "thread_messages" not in front_matter

    # As under a separator-backed block: the old reply and the forward
    # inside it are history, with no forwarded section.
    front_matter, structured = _convert_html(tmp_path, html, ThreadMode.STRUCTURED)
    assert "thread_messages: 2\n" in front_matter
    assert "## Forwarded" not in structured
    assert structured.startswith(f"{AUTHORED}{HISTORY}")
    _, heading, reply = structured.partition(f"\n\n{BOLD_BLOCK_HEADINGS['de_outlook']}\n\n")
    assert heading
    assert reply.startswith("See the forward below.")
    assert "Original PX-69 text." in structured


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("before", ["", NOT_HEADER_BLOCKS["meeting_details"]])
def test_forward_without_a_bold_header_block_is_still_split(
    before: str, mode: ThreadMode, tmp_path: Path
) -> None:
    html = f"{AUTHORED_HTML}{before}{FORWARD_HTML}"

    _front_matter, body = _convert_html(tmp_path, html, mode)

    assert body.startswith("Short PX-71 answer.")
    assert "See the forward below." in body
    if mode is ThreadMode.STRUCTURED:
        assert "## Forwarded from Carol" in body
    assert body.endswith("Original PX-69 text.")


FENCED_BOLD_LABELS = {
    "html_code_block": (
        _convert_html,
        "<p>Intro.</p><pre><code>**Von:** Bob\n**Gesendet:** Dienstag</code></pre>"
        "<p>After PX-76 paragraph.</p>",
    ),
    "plain_text_fence": (
        _convert_text,
        "Intro.\n\n~~~\n**Von:** Bob\n**Gesendet:** Dienstag\n~~~\n\nAfter PX-76 paragraph.",
    ),
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", sorted(FENCED_BOLD_LABELS))
def test_bold_labels_in_fenced_code_stay_in_the_body(
    name: str, mode: ThreadMode, tmp_path: Path
) -> None:
    convert_message, content = FENCED_BOLD_LABELS[name]

    front_matter, body = convert_message(tmp_path, content, mode)

    assert "thread_messages" not in front_matter
    assert "**Von:** Bob" in body
    assert "**Gesendet:** Dienstag" in body
    assert body.endswith("After PX-76 paragraph.")


def test_repeated_addressed_line_splits_where_the_quote_follows(tmp_path: Path) -> None:
    text = f"Latest.\n\n{HEADER}\n\nAuthored PX-78 middle.\n\n{HEADER}\n> Earlier PX-70.\n"

    _front_matter, latest = _convert_text(tmp_path, text, ThreadMode.LATEST)
    assert latest.startswith("Latest.")
    assert latest.endswith("Authored PX-78 middle.")

    front_matter, structured = _convert_text(tmp_path, text, ThreadMode.STRUCTURED)
    assert "thread_messages: 1\n" in front_matter
    body, _, section = structured.partition(HISTORY)
    assert body == latest
    assert "Authored PX-78" not in section
    assert section.endswith("Earlier PX-70.")


@pytest.mark.parametrize("mode", MODES)
def test_repeated_addressed_line_keeps_inline_answers(mode: ThreadMode, tmp_path: Path) -> None:
    text = (
        f"Latest.\n\n{HEADER}\n\nAuthored PX-78 middle.\n\n{HEADER}\n"
        "> First PX-72 question?\n\nFirst PX-73 answer.\n"
    )

    front_matter, body = _convert_text(tmp_path, text, mode)

    assert "thread_messages" not in front_matter
    assert "Authored PX-78 middle." in body
    assert body.endswith("> First PX-72 question?\n\nFirst PX-73 answer.")


@pytest.mark.parametrize("mode", MODES)
def test_indented_addressed_attribution_keeps_inline_answers(
    mode: ThreadMode, tmp_path: Path
) -> None:
    answered = "> First PX-72 question?\n\nFirst PX-73 answer.\n"

    unindented = _convert_text(tmp_path, f"Answers inline:\n\n{HEADER}\n{answered}", mode)
    indented = _convert_text(tmp_path, f"Answers inline:\n\n  {HEADER}\n{answered}", mode)

    assert indented == unindented
    assert indented[1].endswith("First PX-73 answer.")


# Digits around a colon that are not an hh:mm time.
NOT_A_TIME = {
    "ratio": "Use ratio 1:100 for <sam@example.test>:",
    "long_count": "Shipped 123:45 units to <sam@example.test>:",
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", sorted(NOT_A_TIME))
def test_digits_without_a_time_do_not_make_an_attribution(
    name: str, mode: ThreadMode, tmp_path: Path
) -> None:
    text = f"Latest.\n\n{NOT_A_TIME[name]}\n> Mix PX-79.\n"

    front_matter, body = _convert_text(tmp_path, text, mode)

    assert "thread_messages" not in front_matter
    assert "## Earlier message" not in body
    assert body.endswith("Mix PX-79.")


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("blank", [" ", "\t"])
def test_whitespace_line_before_the_quote_counts_as_blank(
    blank: str, mode: ThreadMode, tmp_path: Path
) -> None:
    empty = _convert_text(tmp_path, f"Latest.\n\n{HEADER}\n\n> Earlier PX-70.\n", mode)
    spaced = _convert_text(tmp_path, f"Latest.\n\n{HEADER}\n{blank}\n> Earlier PX-70.\n", mode)

    assert spaced == (empty[0], empty[1].replace(f"{HEADER}\n\n", f"{HEADER}\n{blank}\n"))
    assert spaced[1].startswith("Latest.")
    assert ("Earlier PX-70." in spaced[1]) is (mode is ThreadMode.STRUCTURED)


BALANCED_BOLD_BLOCKS = {
    "colon_inside": "**Von:** Ivan Petrov\n**Gesendet:** Dienstag, 5. März 2024 09:30",
    "colon_outside": "**Von**: Ivan Petrov\n**Gesendet**: Dienstag, 5. März 2024 09:30",
}


@pytest.mark.parametrize("name", sorted(BALANCED_BOLD_BLOCKS))
def test_plain_text_bold_pair_alone_stays_authored(name: str, tmp_path: Path) -> None:
    text = f"Latest.\n\n{BALANCED_BOLD_BLOCKS[name]}\n\nEarlier PX-70.\n"

    for mode in MODES:
        front_matter, body = _convert_text(tmp_path, text, mode)
        assert body == text.strip()
        assert "thread_messages" not in front_matter


UNBALANCED_BOLD_BLOCKS = {
    "unclosed": "**Von: Berlin\n**Gesendet: Dienstag",
    "closed_late": "**Von: Berlin**\n**Gesendet: Dienstag**",
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", sorted(UNBALANCED_BOLD_BLOCKS))
def test_labels_without_balanced_bold_stay_in_the_body(
    name: str, mode: ThreadMode, tmp_path: Path
) -> None:
    text = f"Latest.\n\n{UNBALANCED_BOLD_BLOCKS[name]}\n\nEarlier PX-70.\n"

    front_matter, body = _convert_text(tmp_path, text, mode)

    assert "thread_messages" not in front_matter
    assert "## Earlier message" not in body
    assert body.endswith("Earlier PX-70.")


# Messages where exactly one requirement of the addressed attribution fails.
# Each renders as on main before the rule existed: everything stays in the body.
ONE_ROW_FAILS = {
    "quoted_line": (
        "Latest.\n\n> 09:30, Ivan <ivan@example.test>:\n> Question PX-81?\n\nAnswer PX-80.",
        "Latest.\n\n&gt; 09:30, Ivan <ivan@example.test>:\n&gt; Question PX-81?\n\nAnswer PX-80.",
    ),
    "indented_quoted_line": (
        "Latest.\n\n  > 09:30, Ivan <ivan@example.test>:\n> Question PX-81?\n\nAnswer PX-80.",
        "Latest.\n\n  &gt; 09:30, Ivan <ivan@example.test>:\n&gt; Question PX-81?\n\n"
        "Answer PX-80.",
    ),
    "ratio_not_a_clock_time": (
        "Latest.\n\nI proposed the split 70:30 to <sam@example.test>:\n> Mix PX-79.",
        "Latest.\n\nI proposed the split 70:30 to <sam@example.test>:\n&gt; Mix PX-79.",
    ),
    "hour_24": (
        "Latest.\n\nMeet at 24:00 with <sam@example.test>:\n> Mix PX-79.",
        "Latest.\n\nMeet at 24:00 with <sam@example.test>:\n&gt; Mix PX-79.",
    ),
    "minute_60": (
        "Latest.\n\nMeet at 12:60 with <sam@example.test>:\n> Mix PX-79.",
        "Latest.\n\nMeet at 12:60 with <sam@example.test>:\n&gt; Mix PX-79.",
    ),
    "second_60": (
        "Latest.\n\nMeet at 12:30:60 with <sam@example.test>:\n> Mix PX-79.",
        "Latest.\n\nMeet at 12:30:60 with <sam@example.test>:\n&gt; Mix PX-79.",
    ),
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", sorted(ONE_ROW_FAILS))
def test_line_missing_one_addressed_requirement_stays_in_the_body(
    name: str, mode: ThreadMode, tmp_path: Path
) -> None:
    text, expected = ONE_ROW_FAILS[name]

    front_matter, body = _convert_text(tmp_path, text, mode)

    assert "thread_messages" not in front_matter
    assert body == expected


@pytest.mark.parametrize("time", ["09:30", "9:30", "23:59:59", "0:00"])
def test_clock_times_make_an_addressed_attribution(time: str, tmp_path: Path) -> None:
    text = f"Latest.\n\nTue, 5 Mar 2024 {time} от Ivan <ivan@example.test>:\n> Earlier PX-70.\n"

    _front_matter, latest = _convert_text(tmp_path, text, ThreadMode.LATEST)
    assert latest == "Latest."

    front_matter, structured = _convert_text(tmp_path, text, ThreadMode.STRUCTURED)
    assert "thread_messages: 1\n" in front_matter
    body, _, section = structured.partition(HISTORY)
    assert body == "Latest."
    assert section.endswith("Earlier PX-70.")


# A fence closes only on a line of its own character, at least as long as the
# opening run, with nothing after it but whitespace.
INNER_FENCE_LINES = {
    "shorter_backticks": ("````", "```"),
    "other_character": ("```", "~~~"),
    "info_string": ("```", "```python"),
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", sorted(INNER_FENCE_LINES))
def test_inner_fence_line_does_not_close_the_code_block(
    name: str, mode: ThreadMode, tmp_path: Path
) -> None:
    fence, inner = INNER_FENCE_LINES[name]
    text = (
        f"Intro.\n\n{fence}\n{inner}\n**Von:** Bob\n**Gesendet:** Dienstag\n{fence}\n\n"
        "After PX-76 paragraph."
    )

    front_matter, body = _convert_text(tmp_path, text, mode)

    assert "thread_messages" not in front_matter
    assert body == text
