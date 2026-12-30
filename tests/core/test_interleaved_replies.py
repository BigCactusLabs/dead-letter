"""Plain-text replies answered inline, between or below quoted lines (#358)."""

from __future__ import annotations

import re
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


# Apple Mail quoted attribution (#401) --------------------------------------

APPLE_ATTRIBUTION = "On Jan 1, 2024, at 9:00 AM, Bob <bob@example.com> wrote:"
APPLE_HEADING = "## From Bob <bob@example.com> (Jan 1, 2024, at 9:00 AM)"


def _convert(tmp_path: Path, content_type: str, body: str, mode: ThreadMode, **options: bool) -> str:
    source = tmp_path / "apple.eml"
    source.write_bytes(
        (
            "From: alice@example.com\r\nSubject: Re: numbers\r\nMIME-Version: 1.0\r\n"
            f"Content-Type: {content_type}; charset=utf-8\r\n\r\n{body}"
        ).encode()
    )
    result = convert(
        source, output=tmp_path / f"apple-{mode.value}.md", options=ConvertOptions(thread_mode=mode, **options),
    )
    assert result.success
    return result.output.read_text(encoding="utf-8").split("---\n", 2)[2].strip()


def _apple_html(below: str) -> str:
    attribution = APPLE_ATTRIBUTION.replace("<", "&lt;").replace(">", "&gt;")
    return (
        '<div>Top line.</div><div><br><blockquote type="cite">'
        f"<div>{attribution}</div><div>Can you send the numbers?</div></blockquote></div>{below}"
    )


@pytest.mark.parametrize("mode", MODES)
def test_answer_below_a_quoted_apple_attribution_stays_authored(mode: ThreadMode) -> None:
    text = f"Top line.\n\n> {APPLE_ATTRIBUTION}\n> Can you send the numbers?\n\nMY ANSWER: revenue was 4.2M.\n"

    zones, body, front_matter = _render(text, mode)

    assert body == (
        "Top line.\n\n"
        "> On Jan 1, 2024, at 9:00 AM, Bob <bob@example.com> wrote:\n"
        "> Can you send the numbers?\n\n"
        "MY ANSWER: revenue was 4.2M."
    )
    assert "thread_messages" not in front_matter
    assert [zone.kind for zone in zones] == [ZoneKind.BODY, ZoneKind.QUOTED, ZoneKind.BODY]
    assert zones[1].content == f"{APPLE_ATTRIBUTION}\nCan you send the numbers?"


@pytest.mark.parametrize("mode", MODES)
def test_answers_between_quotes_under_a_quoted_apple_attribution(mode: ThreadMode) -> None:
    text = f"> {APPLE_ATTRIBUTION}\n> Q1?\n\nA1.\n\n> Q2?\n\nA2.\n"

    zones, body, front_matter = _render(text, mode)

    assert body == (
        "> On Jan 1, 2024, at 9:00 AM, Bob <bob@example.com> wrote:\n> Q1?\n\nA1.\n\n> Q2?\n\nA2."
    )
    assert "thread_messages" not in front_matter
    assert [zone.kind for zone in zones] == [
        ZoneKind.QUOTED, ZoneKind.BODY, ZoneKind.QUOTED, ZoneKind.BODY,
    ]


def test_quoted_apple_attribution_credits_only_the_quotes_to_its_author() -> None:
    text = f"Top line.\n\n> {APPLE_ATTRIBUTION}\n> Can you send the numbers?\n\nMY ANSWER.\n"

    zones, _body, _front_matter = _render(text, ThreadMode.STRUCTURED)

    quoted = [zone for zone in zones if zone.kind is ZoneKind.QUOTED]
    assert len(quoted) == 1
    assert quoted[0].metadata["attribution_from"] == "Bob <bob@example.com>"
    assert quoted[0].metadata["attribution_date"] == "Jan 1, 2024, at 9:00 AM"
    assert "MY ANSWER." not in quoted[0].content


@pytest.mark.parametrize("mode", MODES)
def test_answer_below_an_apple_html_quote_stays_authored(tmp_path: Path, mode: ThreadMode) -> None:
    body = _convert(tmp_path, "text/html", _apple_html("<div>MY ANSWER: revenue was 4.2M.</div>"), mode)

    assert body == (
        "Top line.\n\n"
        "> On Jan 1, 2024, at 9:00 AM, Bob <bob@example.com> wrote:\n>\n"
        "> Can you send the numbers?\n\n"
        "MY ANSWER: revenue was 4.2M."
    )


@pytest.mark.parametrize(
    ("content_type", "text"),
    [
        ("text/html", _apple_html("")),
        ("text/plain", f"Top line.\r\n\r\n> {APPLE_ATTRIBUTION}\r\n> Can you send the numbers?\r\n"),
    ],
    ids=["html", "plain"],
)
def test_top_posted_apple_reply_keeps_its_quote_as_history(
    tmp_path: Path, content_type: str, text: str
) -> None:
    latest = _convert(tmp_path, content_type, text, ThreadMode.LATEST)
    structured = _convert(tmp_path, content_type, text, ThreadMode.STRUCTURED)

    assert latest == "Top line."
    assert structured == f"Top line.\n\n{APPLE_HEADING}\n\nCan you send the numbers?"


def test_top_posted_apple_reply_with_a_signature_below_the_quote_is_unchanged(tmp_path: Path) -> None:
    text = f"Top line.\n\n> {APPLE_ATTRIBUTION}\n> Can you send the numbers?\n\n-- \nAlice\n"

    latest = _convert(tmp_path, "text/plain", text, ThreadMode.LATEST, strip_signatures=False)
    structured = _convert(tmp_path, "text/plain", text, ThreadMode.STRUCTURED, strip_signatures=False)

    assert latest == "Top line."
    assert structured == f"Top line.\n\n{APPLE_HEADING}\n\nCan you send the numbers?\n\n-- \nAlice"


def _apple_html_above(below: str) -> str:
    attribution = APPLE_ATTRIBUTION.replace("<", "&lt;").replace(">", "&gt;")
    return (
        f'<div>Top line.</div><div><br><div>{attribution}</div><blockquote type="cite">'
        f"<div>Can you send the numbers?</div></blockquote></div>{below}"
    )


FOOTER = "_" * 47


@pytest.mark.parametrize("strip_signatures", [False, True])
@pytest.mark.parametrize("layout", [_apple_html, _apple_html_above], ids=["inside", "above"])
@pytest.mark.parametrize(
    ("below", "structured_tail"),
    [
        ("<div>-- </div><div>Alice</div>", "\n\n\\--\n\nAlice"),
        (f"<div>{FOOTER}</div><div>list footer</div>", f"\n\n\\{FOOTER}\n\nlist footer"),
    ],
    ids=["signature", "list-footer"],
)
def test_escaped_html_signature_or_footer_below_the_quote_is_not_an_answer(
    tmp_path: Path, layout, below: str, structured_tail: str, strip_signatures: bool
) -> None:
    html = layout(below)

    def run(mode: ThreadMode) -> str:
        source = tmp_path / "trailer.eml"
        source.write_bytes(
            (
                "From: alice@example.com\r\nSubject: Re: numbers\r\nMIME-Version: 1.0\r\n"
                f"Content-Type: text/html; charset=utf-8\r\n\r\n{html}"
            ).encode()
        )
        options = ConvertOptions(thread_mode=mode, strip_signatures=strip_signatures)
        result = convert(source, output=tmp_path / f"trailer-{mode.value}.md", options=options)
        assert result.success
        return result.output.read_text(encoding="utf-8").split("---\n", 2)[2].strip()

    assert run(ThreadMode.LATEST) == "Top line."
    if strip_signatures and "Alice" in below:
        structured_tail = ""
    assert run(ThreadMode.STRUCTURED) == (
        f"Top line.\n\n{APPLE_HEADING}\n\nCan you send the numbers?{structured_tail}"
    )


@pytest.mark.parametrize(
    "attribution",
    [
        "> On Jan 1, 2024, at 9:00 AM, Bob Example\n> <bob@example.com> wrote:",
        "> On Jan 1, 2024, at 9:00 AM, Bob Example <bob@example.com>\n> wrote:",
    ],
    ids=["wrapped-address", "wrapped-verb"],
)
def test_wrapped_quoted_attribution_loses_its_marker_on_every_line(attribution: str) -> None:
    unquoted = re.sub(r"(?m)^> ", "", attribution)

    def zones_for(attribution_lines: str) -> list:
        text = f"Top line.\n\n{attribution_lines}\n> Q?\n\nMY ANSWER.\n\n> more quote\n"
        zones, _body, _front_matter = _render(text, ThreadMode.STRUCTURED)
        return [zone for zone in zones if zone.kind is ZoneKind.QUOTED]

    inline, history = zones_for(attribution)
    above_inline, above_history = zones_for(unquoted)

    assert inline.metadata["inline_attribution"] == unquoted
    assert inline.content == f"{unquoted}\nQ?"
    # The rebuilt history reads the same as when the attribution sits above the quote.
    assert history.content == above_history.content
    assert history.metadata == above_history.metadata
    for key in ("attribution_from", "attribution_date"):
        assert inline.metadata.get(key) == above_inline.metadata.get(key)


@pytest.mark.xfail(
    strict=True, reason="attribution not the first quoted line / nested deeper: follow-up to #401"
)
@pytest.mark.parametrize(
    "quote",
    [
        f">> {APPLE_ATTRIBUTION}\n>> Can you send the numbers?",
        f"> earlier text\n> {APPLE_ATTRIBUTION}\n>> Can you send the numbers?",
    ],
    ids=["nested-attribution", "attribution-not-first-quoted-line"],
)
def test_answer_below_a_quoted_attribution_that_is_not_the_first_quoted_line(
    tmp_path: Path, quote: str
) -> None:
    text = f"Top line.\n\n{quote}\n\nMY ANSWER.\n"

    assert _convert(tmp_path, "text/plain", text, ThreadMode.LATEST).endswith("\n\nMY ANSWER.")
    structured = _convert(tmp_path, "text/plain", text, ThreadMode.STRUCTURED)
    assert structured.endswith("\n\nMY ANSWER.")
    assert APPLE_HEADING not in structured


def test_nested_quoted_attribution_without_an_answer_keeps_its_history(tmp_path: Path) -> None:
    text = f"Top line.\n\n>> {APPLE_ATTRIBUTION}\n>> Can you send the numbers?\n"

    assert _convert(tmp_path, "text/plain", text, ThreadMode.LATEST) == "Top line."
    assert _convert(tmp_path, "text/plain", text, ThreadMode.STRUCTURED) == (
        f"Top line.\n\n{APPLE_HEADING}\n\nCan you send the numbers?"
    )
