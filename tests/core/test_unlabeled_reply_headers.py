"""Reply headers that carry no "wrote" keyword or no separator line.

Webmail attributions that end in the quoted sender's address (``<date> от
Name <address>:``, ``<date>, <time>, "Name" <address>:``) and bold Outlook or
Windows Mail header blocks without a separator line. Fixtures are synthetic.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dead_letter.core import convert
from dead_letter.core.render import render_markdown
from dead_letter.core.text_conversation import parse_email_replies
from dead_letter.core.threads import build_zones
from dead_letter.core.types import ConvertOptions, ParsedEmail, ThreadMode, ZoneKind

MODES = [ThreadMode.LATEST, ThreadMode.STRUCTURED]

AUTHORED_HTML = "<p>Short PX-71 answer.</p><p>Regards,<br>Nadia</p>"
AUTHORED = "Short PX-71 answer.\n\nRegards,\nNadia"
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
    source = tmp_path / "message.eml"
    source.write_text(
        "From: Nadia <nadia@example.test>\n"
        "To: Ivan Petrov <ivan@example.test>\n"
        "Subject: PX-70\n"
        "Date: Tue, 05 Mar 2024 10:00:00 +0000\n"
        "MIME-Version: 1.0\n"
        'Content-Type: text/html; charset="utf-8"\n'
        "Content-Transfer-Encoding: 8bit\n\n"
        f"<html><body>{html}</body></html>\n",
        encoding="utf-8",
    )
    output = tmp_path / f"{mode.value}.md"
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
    assert section.endswith("Earlier PX-70 question?\nIvan")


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


@pytest.mark.parametrize("name", sorted(BOLD_BLOCKS))
def test_bold_header_block_without_separator_starts_history(name: str, tmp_path: Path) -> None:
    html = f"{AUTHORED_HTML}{BOLD_BLOCKS[name]}{QUOTED_HTML}"

    front_matter, latest = _convert_html(tmp_path, html, ThreadMode.LATEST)
    assert latest == AUTHORED
    assert "thread_messages" not in front_matter

    front_matter, structured = _convert_html(tmp_path, html, ThreadMode.STRUCTURED)
    assert "thread_messages: 1\n" in front_matter
    body, _, section = structured.partition("\n\n## Earlier message\n\n")
    assert body == AUTHORED
    assert "Ivan Petrov" in section
    assert section.endswith("Earlier PX-70 question?\n\nIvan")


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
