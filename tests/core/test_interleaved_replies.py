"""Plain-text replies answered inline, between or below quoted lines (#358)."""

from __future__ import annotations

from pathlib import Path

import pytest

from dead_letter.core import convert
from dead_letter.core.render import render_markdown
from dead_letter.core.threads import build_zones
from dead_letter.core.types import ConvertOptions, ParsedEmail, ThreadMode, ZoneKind

ATTRIBUTION = "On Mon, Mar 2, 2026 at 9:30 AM Alice Chen <alice@northwind.example> wrote:"
INTERLEAVED = (
    "Answers inline below:\n\n"
    f"{ATTRIBUTION}\n"
    "> Should we drain pool PT-201 first?\n\n"
    "Yes, drain PT-202 one zone at a time.\n\n"
    "> What surge max for PT-203?\n\n"
    "Keep maxSurge at 2 during PT-204.\n"
)
MODES = [ThreadMode.LATEST, ThreadMode.STRUCTURED]


def _render(text: str, mode: ThreadMode, **options: bool) -> tuple[list, str, dict]:
    opts = ConvertOptions(thread_mode=mode, **options)
    threaded = build_zones(text, options=opts)
    parsed = ParsedEmail(
        source=Path("x.eml"), subject="s", sender="omar@northwind.example", date=None,
        text_body=text, html_body=None, headers={}, attachments=[],
    )
    rendered = render_markdown(parsed, threaded, options=opts)
    return threaded.zones, rendered.body, rendered.front_matter


@pytest.mark.parametrize("mode", MODES)
def test_inline_answers_and_quoted_questions_keep_their_boundaries(mode: ThreadMode) -> None:
    zones, body, front_matter = _render(INTERLEAVED, mode)

    assert body == (
        "Answers inline below:\n\n"
        "On Mon, Mar 2, 2026 at 9:30 AM Alice Chen <alice@northwind.example> wrote:\n\n"
        "> Should we drain pool PT-201 first?\n\n"
        "Yes, drain PT-202 one zone at a time.\n\n"
        "> What surge max for PT-203?\n\n"
        "Keep maxSurge at 2 during PT-204."
    )
    assert "thread_messages" not in front_matter
    assert [zone.kind for zone in zones] == [
        ZoneKind.BODY, ZoneKind.QUOTED, ZoneKind.BODY, ZoneKind.QUOTED, ZoneKind.BODY,
    ]
    assert zones[1].content == "Should we drain pool PT-201 first?"


def test_structured_mode_attributes_inline_quotes_to_their_author() -> None:
    zones, _body, _front_matter = _render(INTERLEAVED, ThreadMode.STRUCTURED)

    quoted = [zone for zone in zones if zone.kind is ZoneKind.QUOTED]
    assert {zone.metadata["attribution_from"] for zone in quoted} == {
        "Alice Chen <alice@northwind.example>"
    }
    assert {zone.metadata["attribution_date"] for zone in quoted} == {"Mon, Mar 2, 2026 at 9:30 AM"}


@pytest.mark.parametrize("mode", MODES)
def test_reply_written_below_the_quote_is_kept(mode: ThreadMode) -> None:
    _zones, body, _front_matter = _render(f"{ATTRIBUTION}\n> question?\n\nMy reply.\n", mode)

    assert body.endswith("wrote:\n\n> question?\n\nMy reply.")


@pytest.mark.parametrize("mode", MODES)
def test_answer_directly_under_a_quoted_line_is_authored(mode: ThreadMode) -> None:
    _zones, body, _front_matter = _render(f"{ATTRIBUTION}\n> Q1\nA1.\n\n> Q2\nA2.\n", mode)

    assert body.endswith("> Q1\n\nA1.\n\n> Q2\n\nA2.")


@pytest.mark.parametrize("mode", MODES)
def test_bare_line_between_quoted_lines_stays_quoted(mode: ThreadMode) -> None:
    text = f"{ATTRIBUTION}\n> a quoted line the mailer\nwrapped here\n> and continued\n\nMy reply.\n"

    _zones, body, _front_matter = _render(text, mode)

    assert body.endswith("> a quoted line the mailer\n> wrapped here\n> and continued\n\nMy reply.")


@pytest.mark.parametrize("mode", MODES)
def test_signature_after_the_last_answer_is_stripped_on_request(mode: ThreadMode) -> None:
    _zones, body, _front_matter = _render(
        INTERLEAVED + "\n-- \nOmar\nSIG_NOISE\n", mode, strip_signatures=True
    )

    assert body.endswith("Keep maxSurge at 2 during PT-204.")
    assert "SIG_NOISE" not in body


def test_quoted_markup_and_nested_levels_are_escaped_inside_the_blockquote() -> None:
    text = f"Intro.\n\n{ATTRIBUTION}\n> Q1 <b>bold</b>\n>> deeper\n\nA1.\n"

    _zones, body, _front_matter = _render(text, ThreadMode.LATEST)

    assert "> Q1 &lt;b&gt;bold&lt;/b&gt;\n> > deeper\n\nA1." in body


def test_quote_below_the_last_answer_is_history() -> None:
    text = (
        f"Intro.\n\n{ATTRIBUTION}\n> Q1\n\nA1.\n\n> rest of the message\n"
        "> On Sun, Mar 1, 2026 at 8:00 AM Bob <bob@x.example> wrote:\n>> oldest\n"
    )

    _zones, latest, _front_matter = _render(text, ThreadMode.LATEST)
    _zones, structured, front_matter = _render(text, ThreadMode.STRUCTURED)

    assert latest.endswith("> Q1\n\nA1.")
    assert front_matter["thread_messages"] == 2
    assert structured.startswith(latest)
    assert "## From Bob <bob@x.example> (Sun, Mar 1, 2026 at 8:00 AM)\n\noldest" in structured
    assert (
        "## From Alice Chen <alice@northwind.example> (Mon, Mar 2, 2026 at 9:30 AM)\n\n"
        "rest of the message"
    ) in structured


@pytest.mark.parametrize(
    "tail",
    [
        "> question?\n> more\n",
        "> question?\n\n-- \nOmar\n",
        "> question?\n\n_______________________________________________\nlist footer\n",
        "> a quoted line the mailer\nwrapped here\n> and continued\n",
    ],
    ids=["quote-only", "signature", "list-footer", "wrapped-quote"],
)
def test_top_posted_replies_still_drop_the_quote_in_latest_mode(tail: str) -> None:
    text = f"Top reply.\n\n{ATTRIBUTION}\n{tail}"

    zones, latest, _front_matter = _render(text, ThreadMode.LATEST)
    _zones, structured, front_matter = _render(text, ThreadMode.STRUCTURED)

    assert latest == "Top reply."
    assert not any(zone.metadata.get("inline_quote") for zone in zones)
    assert front_matter["thread_messages"] == 1
    assert structured.startswith(
        "Top reply.\n\n## From Alice Chen <alice@northwind.example> (Mon, Mar 2, 2026 at 9:30 AM)"
    )


def test_unquoted_outlook_history_is_not_read_as_inline_answers() -> None:
    text = (
        "Top.\n\n-----Original Message-----\nFrom: A <a@x.example>\nSent: Monday\n"
        "To: B\nSubject: s\n\nold text\n"
    )

    zones, latest, _front_matter = _render(text, ThreadMode.LATEST)

    assert latest == "Top."
    assert not any(zone.metadata.get("inline_quote") for zone in zones)


@pytest.mark.parametrize("mode", MODES)
def test_convert_keeps_inline_answers_from_an_eml(tmp_path: Path, mode: ThreadMode) -> None:
    source = tmp_path / "inline.eml"
    source.write_text(
        "From: omar@northwind.example\nTo: alice@northwind.example\n"
        "Subject: Re: upgrade\nContent-Type: text/plain; charset=utf-8\n\n" + INTERLEAVED,
        encoding="utf-8",
    )
    output = tmp_path / "inline.md"

    result = convert(source, output=output, options=ConvertOptions(thread_mode=mode))

    assert result.success
    markdown = output.read_text(encoding="utf-8")
    assert "\n> Should we drain pool PT-201 first?\n\nYes, drain PT-202 one zone at a time.\n" in markdown
    assert "\n> What surge max for PT-203?\n\nKeep maxSurge at 2 during PT-204.\n" in markdown
