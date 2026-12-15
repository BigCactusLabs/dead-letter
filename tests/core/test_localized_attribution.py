"""Plain-text replies under German, French and Spanish attribution lines (#365)."""

from __future__ import annotations

from pathlib import Path

import pytest

from dead_letter.core import convert
from dead_letter.core.render import render_markdown
from dead_letter.core.text_conversation import parse_email_replies
from dead_letter.core.threads import build_zones
from dead_letter.core.types import ConvertOptions, ParsedEmail, ThreadMode, ZoneKind

FIXTURES = Path(__file__).parent / "fixtures"
MODES = [ThreadMode.LATEST, ThreadMode.STRUCTURED]

# (attribution as the mailer writes it, section heading in structured mode)
ATTRIBUTIONS = {
    "de_thunderbird": (
        "Am 12.03.2024 um 10:15 schrieb Max Mustermann:",
        "## From Max Mustermann (12.03.2024 um 10:15)",
    ),
    "de_apple_mail": (
        "Am 12.03.2024 um 10:15 schrieb Max Mustermann <max@example.test>:",
        "## From Max Mustermann <max@example.test> (12.03.2024 um 10:15)",
    ),
    "de_gmail": (
        "Am Mo., 3. Feb. 2025 um 10:15 Uhr schrieb Max Mustermann <max@example.test>:",
        "## From Max Mustermann <max@example.test> (Mo., 3. Feb. 2025 um 10:15 Uhr)",
    ),
    "de_gmail_wrapped_in_address": (
        "Am Mo., 3. Feb. 2025 um 10:15 Uhr schrieb Maximilian Mustermann <\n"
        "maximilian.mustermann@example.test>:",
        "## From Maximilian Mustermann <maximilian.mustermann@example.test> "
        "(Mo., 3. Feb. 2025 um 10:15 Uhr)",
    ),
    "de_wrapped_after_keyword": (
        "Am Mo., 3. Feb. 2025 um 10:15 Uhr schrieb\n"
        "Maximilian Mustermann <maximilian.mustermann@example.test>:",
        "## From Maximilian Mustermann <maximilian.mustermann@example.test> "
        "(Mo., 3. Feb. 2025 um 10:15 Uhr)",
    ),
    "de_wrapped_before_keyword": (
        "Am Mo., 3. Feb. 2025 um 10:15 Uhr\n"
        "schrieb Maximilian Mustermann <maximilian.mustermann@example.test>:",
        "## From Maximilian Mustermann <maximilian.mustermann@example.test> "
        "(Mo., 3. Feb. 2025 um 10:15 Uhr)",
    ),
    "fr_thunderbird": (
        "Le 12/03/2024 à 10:15, Jean Dupont a écrit :",
        "## From Jean Dupont (12/03/2024 à 10:15)",
    ),
    "fr_no_break_space": (
        "Le 12 mars 2024 à 10:15, Jean Dupont <jean@example.test> a écrit :",
        "## From Jean Dupont <jean@example.test> (12 mars 2024 à 10:15)",
    ),
    "fr_narrow_no_break_space": (
        "Le 12 mars 2024 à 10:15, Jean Dupont <jean@example.test> a écrit :",
        "## From Jean Dupont <jean@example.test> (12 mars 2024 à 10:15)",
    ),
    "fr_no_space_before_colon": (
        "Le 12 mars 2024 à 10:15, Jean Dupont a écrit:",
        "## From Jean Dupont (12 mars 2024 à 10:15)",
    ),
    "fr_gmail_wrapped_before_keyword": (
        "Le lun. 2 mars 2026 à 14:10, Camille Laurent <camille@example.test>\na écrit :",
        "## From Camille Laurent <camille@example.test> (lun. 2 mars 2026 à 14:10)",
    ),
    "fr_gmail_wrapped_in_address": (
        "Le lun. 2 mars 2026 à 14:10, Camille Laurent <\ncamille@example.test> a écrit :",
        "## From Camille Laurent <camille@example.test> (lun. 2 mars 2026 à 14:10)",
    ),
    "es_thunderbird": (
        "El 12/03/2024 a las 10:15, Juan Pérez escribió:",
        "## From Juan Pérez (12/03/2024 a las 10:15)",
    ),
    "es_gmail": (
        "El lun, 3 feb 2025 a las 10:15, Juan Pérez (<juan@example.test>) escribió:",
        "## From Juan Pérez (<juan@example.test>) (lun, 3 feb 2025 a las 10:15)",
    ),
    "es_gmail_wrapped": (
        "El lun, 3 feb 2025 a las 10:15, Juan Pérez (<juan@example.test>)\nescribió:",
        "## From Juan Pérez (<juan@example.test>) (lun, 3 feb 2025 a las 10:15)",
    ),
    "es_without_accent": (
        "El 12/03/2024 a las 10:15, Juan Perez escribio:",
        "## From Juan Perez (12/03/2024 a las 10:15)",
    ),
}

# Text that only resembles an attribution line; all of it is the sender's.
NOT_ATTRIBUTIONS = {
    "de_prose_without_date": "Am Montag schrieb ich dir folgendes:\nBitte lies es.",
    "de_no_closing_colon": "Am 12.03.2024 um 10:15 schrieb Max einen Brief\nund dann nichts.",
    "de_wrapped_prose_without_address": (
        "Am 3. Mai schrieb Max einen Brief\nund ich antworte nun so:\nHallo"
    ),
    "de_not_at_line_start": "Wie am 12.03.2024 um 10:15 schrieb Max:\nalt",
    "de_three_lines": (
        "Am Mo., 3. Feb. 2025 um 10:15 Uhr\nschrieb Maximilian Mustermann <\n"
        "maximilian.mustermann@example.test>:\nalt"
    ),
    "fr_prose_without_date": "Le client a écrit :\nancien",
    "fr_keyword_mid_line": "Le 12 mars, Jean a écrit : bonjour à tous\nsuite",
    "fr_wrapped_prose_without_address": "Le 12 mars il est venu\net il a écrit :\nBonjour",
    "es_prose_without_date": "El cliente escribió:\nviejo",
    "es_keyword_mid_line": "El 3 de mayo Juan escribió: hola\nmás",
}


def _render(text: str, mode: ThreadMode) -> tuple[list, str, dict]:
    opts = ConvertOptions(thread_mode=mode)
    threaded = build_zones(text, options=opts)
    parsed = ParsedEmail(
        source=Path("x.eml"), subject="s", sender="omar@example.test", date=None,
        text_body=text, html_body=None, headers={}, attachments=[],
    )
    rendered = render_markdown(parsed, threaded, options=opts)
    return threaded.zones, rendered.body, rendered.front_matter


@pytest.mark.parametrize("name", sorted(ATTRIBUTIONS))
def test_top_posted_reply_is_split_from_its_quoted_history(name: str) -> None:
    attribution, heading = ATTRIBUTIONS[name]
    text = f"Latest PT-365 answer.\n\n{attribution}\n> Earlier PT-364 question.\n"

    _zones, latest, latest_front_matter = _render(text, ThreadMode.LATEST)
    assert latest == "Latest PT-365 answer."
    assert "thread_messages" not in latest_front_matter

    zones, structured, front_matter = _render(text, ThreadMode.STRUCTURED)
    assert structured == f"Latest PT-365 answer.\n\n{heading}\n\nEarlier PT-364 question."
    assert front_matter["thread_messages"] == 1
    assert [zone.kind for zone in zones] == [ZoneKind.BODY, ZoneKind.QUOTED]


@pytest.mark.parametrize("name", sorted(ATTRIBUTIONS))
def test_reply_parser_reports_the_whole_attribution_as_one_header(name: str) -> None:
    attribution, _heading = ATTRIBUTIONS[name]

    replies = parse_email_replies(f"Latest.\n\n{attribution}\n> Earlier.\n")

    assert [reply.headers for reply in replies] == ["", attribution]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", sorted(NOT_ATTRIBUTIONS))
def test_attribution_lookalike_stays_authored(name: str, mode: ThreadMode) -> None:
    text = NOT_ATTRIBUTIONS[name]

    zones, _body, front_matter = _render(text, mode)

    assert [(zone.kind, zone.content) for zone in zones] == [(ZoneKind.BODY, text)]
    assert "thread_messages" not in front_matter


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", ["de_apple_mail", "fr_thunderbird", "es_gmail"])
def test_inline_answers_stay_under_a_localized_attribution(name: str, mode: ThreadMode) -> None:
    attribution, _heading = ATTRIBUTIONS[name]
    text = (
        "Answers inline:\n\n"
        f"{attribution}\n"
        "> First PT-361 question?\n\n"
        "First PT-362 answer.\n\n"
        "> Second PT-363 question?\n\n"
        "Second PT-364 answer.\n"
    )

    zones, body, front_matter = _render(text, mode)

    assert body == (
        "Answers inline:\n\n"
        f"{attribution}\n\n"
        "> First PT-361 question?\n\n"
        "First PT-362 answer.\n\n"
        "> Second PT-363 question?\n\n"
        "Second PT-364 answer."
    )
    assert "thread_messages" not in front_matter
    assert [zone.kind for zone in zones] == [
        ZoneKind.BODY, ZoneKind.QUOTED, ZoneKind.BODY, ZoneKind.QUOTED, ZoneKind.BODY,
    ]


def test_nested_localized_attributions_split_into_one_section_each(tmp_path: Path) -> None:
    fixture = FIXTURES / "multilingual_thread.eml"

    latest = tmp_path / "latest.md"
    assert convert(fixture, output=latest, options=ConvertOptions()).success
    assert latest.read_text(encoding="utf-8").split("---\n", 2)[2] == "\nCarol latest reply.\n"

    structured = tmp_path / "structured.md"
    options = ConvertOptions(thread_mode=ThreadMode.STRUCTURED)
    assert convert(fixture, output=structured, options=options).success
    text = structured.read_text(encoding="utf-8")
    assert "thread_messages: 2\n" in text
    assert text.split("---\n", 2)[2] == (
        "\nCarol latest reply.\n\n"
        "## From Alice <alice@example.com> (mar. 3 mars 2026 à 09:50)\n\n"
        "Alice original.\n\n"
        "## From Bob <bob@example.com> (Mittwoch, 4. März 2026 um 09:55)\n\n"
        "Bob reply.\n"
    )
