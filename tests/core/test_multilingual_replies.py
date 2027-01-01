"""Reply, forward and footer wording in the nine supported locales.

Plain-text and HTML messages for en, de, fr, es, nl, it, ja, zh-Hans and ru.
The Apple Mail attributions follow that client's own localized strings. All
messages are synthetic.
"""

from __future__ import annotations

from email.message import EmailMessage
from html import escape
from pathlib import Path

import pytest

from dead_letter.core import convert
from dead_letter.core._pipeline import _attachment_reference_without_attachments_warning
from dead_letter.core.attribution import attribution_lead_lines, parse_attribution_line
from dead_letter.core.forwarding import (
    DISCLAIMER_LABELS,
    OUTLOOK_HEADER_LABELS,
    OUTLOOK_HISTORY_LABELS,
    OUTLOOK_SEPARATOR_LABELS,
    parse_forward_headers,
)
from dead_letter.core.text_conversation import is_outlook_separator_line, parse_email_replies
from dead_letter.core.threads import build_zones
from dead_letter.core.types import ConvertOptions, ThreadMode, ZoneKind

LOCALES = ["en", "de", "fr", "es", "nl", "it", "ja", "zh-Hans", "ru"]
MODES = [ThreadMode.LATEST, ThreadMode.STRUCTURED]
ALICE = "Alice <alice@example.test>"

# locale -> (attribution line, date in the heading); every sender is ALICE.
ATTRIBUTIONS = {
    "en": (f"On Thu, Mar 5, 2026 at 10:23 AM {ALICE} wrote:", "Thu, Mar 5, 2026 at 10:23 AM"),
    "de": (f"Am 05.03.2026 um 10:23 schrieb {ALICE}:", "05.03.2026 um 10:23"),
    "fr": (f"Le 5 mars 2026 à 10:23, {ALICE} a écrit\u00a0:", "5 mars 2026 à 10:23"),
    "es": (f"El 5 mar 2026, a las 10:23, {ALICE} escribió:", "5 mar 2026, a las 10:23"),
    "nl": (f"Op 5 mrt 2026, om 10:23 heeft {ALICE} het volgende geschreven:", "5 mrt 2026, om 10:23"),
    "it": (f"Il giorno 5 mar 2026, alle ore 10:23, {ALICE} ha scritto:", "5 mar 2026, alle ore 10:23"),
    "ja": (f"2026/03/05 10:23、{ALICE}のメール:", "2026/03/05 10:23"),
    "zh-Hans": (f"2026年3月5日 10:23，{ALICE} 写道：", "2026年3月5日 10:23"),
    "ru": (f"5 марта 2026 г., в 10:23, {ALICE} написал(а):", "5 марта 2026 г., в 10:23"),
}

# The other forms webmail and desktop clients write: (line, sender, date).
OTHER_FORMS = {
    "nl_gmail": (f"Op do 5 mrt 2026 om 10:23 schreef {ALICE}:", ALICE, "do 5 mrt 2026 om 10:23"),
    "nl_thunderbird": ("Op 05-03-2026 om 10:23 schreef Alice:", "Alice", "05-03-2026 om 10:23"),
    "nl_wrapped_in_address": (
        "Op do 5 mrt 2026 om 10:23 schreef Alice <\nalice@example.test>:", ALICE, "do 5 mrt 2026 om 10:23",
    ),
    "it_gmail": (
        f"Il giorno gio 5 mar 2026 alle ore 10:23 {ALICE} ha scritto:", ALICE, "gio 5 mar 2026 alle ore 10:23",
    ),
    "it_thunderbird": ("Il 05/03/2026 10:23, Alice ha scritto:", "Alice", "05/03/2026 10:23"),
    "it_wrapped_before_keyword": (
        f"Il giorno gio 5 mar 2026 alle ore 10:23 {ALICE}\nha scritto:", ALICE, "gio 5 mar 2026 alle ore 10:23",
    ),
    "ja_gmail": (f"2026年3月5日(木) 10:23 {ALICE}:", ALICE, "2026年3月5日(木) 10:23"),
    "ja_gmail_full_width_colon": (f"2026年3月5日(木) 10:23 {ALICE}：", ALICE, "2026年3月5日(木) 10:23"),
    "ja_gmail_wrapped": (
        "2026年3月5日(木) 10:23 Alice\n<alice@example.test>:", ALICE, "2026年3月5日(木) 10:23",
    ),
    "ja_message": ("2026年3月5日 10:23 Aliceのメッセージ：", "Alice", "2026年3月5日 10:23"),
    "ja_post": ("2026年3月5日 午前10:23 Alice の書き込み:", "Alice", "2026年3月5日 午前10:23"),
    "ja_kanji_clock": ("2026年3月5日木曜日 10時23分 Aliceさんは書きました:", "Alice", "2026年3月5日木曜日 10時23分"),
    "zh_netease": ("在 2026-03-05 10:23:00，Alice 写道：", "Alice", "2026-03-05 10:23:00"),
    "zh_gmail": (f"{ALICE} 于2026年3月5日周四 10:23写道：", ALICE, "2026年3月5日周四 10:23"),
    "zh_gmail_wrapped_before_date": (
        f"{ALICE}\n于2026年3月5日周四 10:23写道：", ALICE, "2026年3月5日周四 10:23",
    ),
    "zh_gmail_wrapped_in_date": (
        f"{ALICE} 于2026年3月5日周四\n10:23写道：", ALICE, "2026年3月5日周四 10:23",
    ),
    "ru_thunderbird": ("05.03.2026 10:23, Alice пишет:", "Alice", "05.03.2026 10:23"),
    "ru_feminine": ("чт, 5 мар. 2026 г. в 10:23, Алиса написала:", "Алиса", "чт, 5 мар. 2026 г. в 10:23"),
    "ru_imperfective": ("5 марта 2026 г. в 10:23, Alice писал(а):", "Alice", "5 марта 2026 г. в 10:23"),
    "ru_wrapped": (
        "5 марта 2026 г. в 10:23, Alice\n<alice@example.test> написал:", ALICE, "5 марта 2026 г. в 10:23",
    ),
}
# Accepted only above a ">"-quoted line: no clock time, or no keyword.
NEEDS_QUOTE = {
    "nl_date_only": ("Op 5 maart 2026 schreef Alice:", "Alice", "5 maart 2026"),
    "it_date_only": ("Il 5 marzo 2026 Alice ha scritto:", "Alice", "5 marzo 2026"),
    "ja_bare_name": ("2026年3月5日(木) 10:23 田中太郎:", "田中太郎", "2026年3月5日(木) 10:23"),
    "zh_date_only": ("在 2026年3月5日，Alice 写道：", "Alice", "2026年3月5日"),
    "ru_date_only": ("5 марта 2026 г., Алиса написала:", "Алиса", "5 марта 2026 г."),
    "ru_gmail": (f"чт, 5 мар. 2026 г. в 10:23, {ALICE}:", ALICE, "чт, 5 мар. 2026 г. в 10:23"),
}
ALL_FORMS = {
    **{locale: (line, ALICE, date) for locale, (line, date) in ATTRIBUTIONS.items()},
    **OTHER_FORMS,
    **NEEDS_QUOTE,
}

# Authored text that shares words, dates or a closing colon with a header.
PROSE = [
    "Op 5 maart schreef ik dit voorstel:",
    "Op 5 maart 2026 schreef de directie het volgende aan alle klanten:",
    "Op maandag schreef Jan:",
    "Op 5 maart 2026 om 10:23 schreef Jan een brief.",
    "Il 5 marzo alle 10:30 il cliente ha scritto:",
    "Il cliente ha scritto:",
    "Il 5 marzo 2026 alle 10:30 Anna ha scritto: confermo tutto",
    "2026年3月5日 10:23 会議の議題：",
    "2026年3月5日(木) 10:00 打ち合わせの内容は以下の通りです：",
    "2026年3月5日の会議のメッセージ：",
    "本日のメッセージ：",
    "元のメッセージを確認してください。",
    "2026年3月5日 10:00 会议议程：",
    "鲁迅于1926年3月5日写道：",
    "在2026年3月5日，小王写道：",
    "他在信中写道：",
    "原始邮件",
    "5 марта 2026 года Пушкин написал:",
    "5 марта 2026 г. в 10:23 начнётся встреча, повестка:",
    "Он написал:",
]


def _message(body: str, subtype: str, directory: Path) -> Path:
    message = EmailMessage()
    message["From"] = "Bob <bob@example.test>"
    message["To"] = ALICE
    message["Subject"] = "Plan"
    message["Date"] = "Thu, 05 Mar 2026 12:15:00 +0000"
    message.set_content(body, subtype=subtype, charset="utf-8")
    source = directory / "message.eml"
    source.write_bytes(bytes(message))
    return source


def _convert(body: str, subtype: str, tmp_path: Path, **options: object) -> tuple[str, str]:
    source = _message(body, subtype, tmp_path)
    output = tmp_path / "message.md"
    result = convert(source, output=output, options=ConvertOptions(**options))  # type: ignore[arg-type]
    assert result.success, result.error
    front_matter, _, rendered = output.read_text(encoding="utf-8")[4:].partition("---\n")
    output.unlink()
    return front_matter, rendered.strip()


def _zones(text: str, mode: ThreadMode = ThreadMode.LATEST, **options: bool):
    return build_zones(text, options=ConvertOptions(thread_mode=mode, **options)).zones


def _html_reply(locale: str, wrapper: str) -> str:
    line = escape(ATTRIBUTIONS[locale][0], quote=False)
    quoted = "<blockquote><p>Earlier question?</p></blockquote>"
    if wrapper == "gmail":
        history = f'<div class="gmail_quote"><div class="gmail_attr">{line}<br></div>{quoted}</div>'
    else:
        history = f"<div>{line}</div>{quoted}"
    return f"<html><body><p>Latest answer.</p>{history}</body></html>"


# --- Attribution lines --------------------------------------------------------


@pytest.mark.parametrize("name", sorted(ALL_FORMS))
def test_attribution_line_names_its_sender_and_date(name: str) -> None:
    line, sender, date = ALL_FORMS[name]

    match = parse_attribution_line(f"{line}\nEarlier question?\n")

    assert match is not None
    assert (match.metadata.from_, match.metadata.date) == (sender, date)
    assert match.matched_text == f"{line}\n"


@pytest.mark.parametrize("name", sorted(ALL_FORMS))
def test_plain_reply_splits_above_a_quote(name: str) -> None:
    line, sender, date = ALL_FORMS[name]
    text = f"Latest answer.\n\n{line}\n> Earlier question?\n"

    assert [reply.headers for reply in parse_email_replies(text)] == ["", line]
    assert [zone.content for zone in _zones(text) if zone.kind is ZoneKind.BODY] == ["Latest answer."]
    body, quoted = _zones(text, ThreadMode.STRUCTURED)
    assert body.content == "Latest answer."
    assert quoted.content == "Earlier question?"
    assert (quoted.metadata["attribution_from"], quoted.metadata["attribution_date"]) == (sender, date)


@pytest.mark.parametrize("name", sorted({*ATTRIBUTIONS, *OTHER_FORMS}))
def test_plain_reply_with_full_evidence_needs_no_quote_marks(name: str) -> None:
    line, _sender, _date = ALL_FORMS[name]

    zones = _zones(f"Latest answer.\n\n{line}\nEarlier question?\n")

    assert [zone.kind for zone in zones] == [ZoneKind.BODY, ZoneKind.QUOTED]
    assert zones[0].content == "Latest answer."


@pytest.mark.parametrize("name", sorted(NEEDS_QUOTE))
def test_weaker_line_without_a_quote_below_stays_authored(name: str) -> None:
    text = f"Latest answer.\n\n{NEEDS_QUOTE[name][0]}\nMore of the answer."

    assert [(zone.kind, zone.content) for zone in _zones(text)] == [(ZoneKind.BODY, text)]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("line", PROSE)
def test_prose_that_resembles_a_header_stays_authored(line: str, mode: ThreadMode) -> None:
    text = f"Latest answer.\n\n{line}\nMore of the answer."

    zones = _zones(text, mode, strip_quoted_headers=True, strip_disclaimers=True)

    assert [(zone.kind, zone.content) for zone in zones] == [(ZoneKind.BODY, text)]


def test_history_starts_at_the_quoted_copy_of_a_repeated_line() -> None:
    line = NEEDS_QUOTE["ja_bare_name"][0]
    text = f"{line}\nauthored\n\n{line}\n> Earlier question?"

    zones = _zones(text)

    assert [zone.content for zone in zones] == [f"{line}\nauthored", f"{line}\n> Earlier question?"]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("locale", LOCALES)
def test_inline_answers_stay_in_place(locale: str, mode: ThreadMode) -> None:
    line = ATTRIBUTIONS[locale][0]
    text = f"Inline:\n\n{line}\n> One?\n\nFirst answer.\n\n> Two?\n\nSecond answer."

    zones = _zones(text, mode)

    assert [zone.content for zone in zones] == [
        f"Inline:\n\n{line}", "One?", "First answer.", "Two?", "Second answer.",
    ]


# --- Whole messages, plain text and HTML -------------------------------------


@pytest.mark.parametrize("locale", LOCALES)
def test_plain_text_reply_message(locale: str, tmp_path: Path) -> None:
    line, date = ATTRIBUTIONS[locale]
    body = f"Latest answer.\n\n{line}\n> Earlier question?\n"

    _front_matter, latest = _convert(body, "plain", tmp_path)
    assert latest == "Latest answer."

    front_matter, structured = _convert(body, "plain", tmp_path, thread_mode=ThreadMode.STRUCTURED)
    assert "thread_messages: 1\n" in front_matter
    assert structured == f"Latest answer.\n\n## From {ALICE} ({date})\n\nEarlier question?"


@pytest.mark.parametrize("wrapper", ["gmail", "bare_blockquote"])
@pytest.mark.parametrize("locale", LOCALES)
def test_html_reply_message(locale: str, wrapper: str, tmp_path: Path) -> None:
    body = _html_reply(locale, wrapper)

    _front_matter, latest = _convert(body, "html", tmp_path)
    assert latest == "Latest answer."

    front_matter, structured = _convert(body, "html", tmp_path, thread_mode=ThreadMode.STRUCTURED)
    assert "thread_messages: 1\n" in front_matter
    assert structured == (
        f"Latest answer.\n\n## From {ALICE} ({ATTRIBUTIONS[locale][1]})\n\nEarlier question?"
    )


# locale -> Outlook labels for sender, date, recipient, copy and subject.
OUTLOOK_LABELS = {
    "en": ("From:", "Sent:", "To:", "Cc:", "Subject:"),
    "de": ("Von:", "Gesendet:", "An:", "Cc:", "Betreff:"),
    "fr": ("De\u00a0:", "Envoyé\u00a0:", "À\u00a0:", "Cc\u00a0:", "Objet\u00a0:"),
    "es": ("De:", "Enviado el:", "Para:", "CC:", "Asunto:"),
    "nl": ("Van:", "Verzonden:", "Aan:", "CC:", "Onderwerp:"),
    "it": ("Da:", "Inviato:", "A:", "Cc:", "Oggetto:"),
    "ja": ("差出人:", "送信日時:", "宛先:", "CC:", "件名:"),
    "zh-Hans": ("发件人：", "发送时间：", "收件人：", "抄送：", "主题："),
    "ru": ("От:", "Отправлено:", "Кому:", "Копия:", "Тема:"),
}
OUTLOOK_VALUES = (ALICE, "05.03.2026 10:23", "Bob <bob@example.test>", "Eve <eve@example.test>", "Plan")
SEPARATORS = dict(zip(LOCALES, [
    "Original Message", "Ursprüngliche Nachricht", "Message d'origine", "Mensaje original",
    "Oorspronkelijk bericht", "Messaggio originale", "元のメッセージ", "原始邮件", "Исходное сообщение",
], strict=True))
OUTLOOK_HEADING = f"## From {ALICE} (05.03.2026 10:23) — Plan"


def _outlook_lines(locale: str) -> list[str]:
    return [f"{label} {value}" for label, value in zip(OUTLOOK_LABELS[locale], OUTLOOK_VALUES, strict=True)]


@pytest.mark.parametrize("separator", ["dashed", "underscores", "none"])
@pytest.mark.parametrize("locale", LOCALES)
def test_plain_outlook_reply(locale: str, separator: str, tmp_path: Path) -> None:
    line = {"dashed": f"-----{SEPARATORS[locale]}-----\n", "underscores": "_" * 32 + "\n", "none": ""}[separator]
    block = "\n".join(_outlook_lines(locale))
    body = f"Latest answer.\n\n{line}{block}\n\nEarlier question?\n"

    _front_matter, latest = _convert(body, "plain", tmp_path)
    assert latest == "Latest answer."

    front_matter, structured = _convert(body, "plain", tmp_path, thread_mode=ThreadMode.STRUCTURED)
    assert "thread_messages: 1\n" in front_matter
    assert structured == f"Latest answer.\n\n{OUTLOOK_HEADING}\n\nEarlier question?"


@pytest.mark.parametrize("wrapper", ['<div id="divRplyFwdMsg">', "<div>"])
@pytest.mark.parametrize("locale", LOCALES)
def test_html_outlook_reply(locale: str, wrapper: str, tmp_path: Path) -> None:
    block = "<br>".join(
        f"<b>{label}</b> {escape(value, quote=False)}"
        for label, value in zip(OUTLOOK_LABELS[locale], OUTLOOK_VALUES, strict=True)
    )
    body = (
        f"<html><body><p>Latest answer.</p>{wrapper}<p>{block}</p></div>"
        "<div><p>Earlier question?</p></div></body></html>"
    )

    _front_matter, latest = _convert(body, "html", tmp_path)
    assert latest == "Latest answer."

    front_matter, structured = _convert(body, "html", tmp_path, thread_mode=ThreadMode.STRUCTURED)
    assert "thread_messages: 1\n" in front_matter
    assert structured == f"Latest answer.\n\n{OUTLOOK_HEADING}\n\nEarlier question?"


@pytest.mark.parametrize("locale", LOCALES)
def test_outlook_block_parses_in_plain_and_bold_text(locale: str) -> None:
    for bold in (False, True):
        lines = [
            f"**{label}** {value}" if bold else f"{label} {value}"
            for label, value in zip(OUTLOOK_LABELS[locale], OUTLOOK_VALUES, strict=True)
        ]
        text = "\n".join(lines) + "\n\nEarlier question?\n"
        match = parse_attribution_line(text)
        assert match is not None
        assert match.metadata.from_ == ALICE
        assert match.metadata.date == "05.03.2026 10:23"
        assert match.metadata.subject == "Plan"
        assert text[match.consumed_end:] == "Earlier question?\n"


@pytest.mark.parametrize("locale", LOCALES)
def test_two_outlook_labels_without_a_separator_stay_authored(locale: str) -> None:
    sender, date, recipient, _copy, subject = _outlook_lines(locale)
    for pair in ([sender, date], [recipient, subject], [sender, subject]):
        text = "Latest answer.\n\n" + "\n".join(pair) + "\n\nMore of the answer."
        assert [zone.content for zone in _zones(text)] == [text]


def test_short_outlook_labels_in_a_transcript_stay_authored() -> None:
    text = "Interview:\n\nA: yes\nA: no\nDe: maybe\nAn: later\nDa: never\n\nThat is all."

    assert [zone.content for zone in _zones(text)] == [text]
    assert [reply.headers for reply in parse_email_replies(text)] == [""]


@pytest.mark.parametrize("locale", LOCALES)
def test_separator_label_needs_its_dashes(locale: str) -> None:
    label = SEPARATORS[locale]
    assert is_outlook_separator_line(f"-----{label}-----")
    assert is_outlook_separator_line(f"--- {label} ---")
    assert not is_outlook_separator_line(label)
    assert not is_outlook_separator_line(f"-----{label}----- x")


def test_history_tables_cover_every_locale_and_leave_forwards_alone() -> None:
    assert len(OUTLOOK_SEPARATOR_LABELS) == len(LOCALES)
    for field, labels in OUTLOOK_HEADER_LABELS.items():
        assert OUTLOOK_HISTORY_LABELS[field][:len(labels)] == labels
    parsed = parse_forward_headers("От: Alice\nТема: План\n\nТекст")
    assert parsed == ({"from": "Alice"}, "Тема: План\n\nТекст")


FORWARD_MARKERS = {
    "en": "-------- Forwarded Message --------",
    "de": "-------- Weitergeleitete Nachricht --------",
    "fr": "-------- Message transféré --------",
    "es": "-------- Mensaje reenviado --------",
    "nl": "-------- Doorgestuurd bericht --------",
    "it": "-------- Messaggio inoltrato --------",
    "ja": "-------- メッセージを転送 --------",
    "zh-Hans": "-------- 转发的消息 --------",
    "ru": "-------- Перенаправленное сообщение --------",
}


@pytest.mark.parametrize("subtype", ["plain", "html"])
@pytest.mark.parametrize("locale", LOCALES)
def test_forward_message(locale: str, subtype: str, tmp_path: Path) -> None:
    lines = [FORWARD_MARKERS[locale], *_outlook_lines(locale)[:3]]
    if subtype == "plain":
        body = "For you.\n\n" + "\n".join(lines) + "\n\nForwarded text.\n"
    else:
        header = "<br>".join(escape(line, quote=False) for line in lines)
        body = (
            f'<html><body><p>For you.</p><div class="gmail_quote"><div>{header}<br></div>'
            "<br><p>Forwarded text.</p></div></body></html>"
        )

    _front_matter, latest = _convert(body, subtype, tmp_path)
    assert latest.startswith("For you.")
    assert latest.endswith("Forwarded text.")
    assert FORWARD_MARKERS[locale].strip("- ") in latest

    front_matter, structured = _convert(body, subtype, tmp_path, thread_mode=ThreadMode.STRUCTURED)
    assert "thread_messages: 1\n" in front_matter
    assert f"## Forwarded from {ALICE} (05.03.2026 10:23)" in structured
    assert structured.startswith("For you.")
    assert structured.endswith("Forwarded text.")


# --- Missing attachments ------------------------------------------------------

ATTACHMENT_SENTENCES = [
    "Please find attached the report.",
    "Im Anhang finden Sie den Bericht.",
    "Veuillez trouver ci-joint le rapport.",
    "Adjunto encontrará el informe.",
    "In de bijlage vindt u het rapport.",
    "In allegato trova il rapporto.",
    "添付ファイルをご確認ください。",
    "报告请见附件。",
    "Отчёт во вложении.",
]
NO_ATTACHMENT_SENTENCES = [
    "Siehe Anhang A des Vertrags.",
    "Le document joint la théorie à la pratique.",
    "Volver adjunto al equipo no es una opción.",
    "Zie bijlage 2 van het contract.",
    "L'allegato tecnico del contratto è in vigore.",
    "後ほど資料を添付します。",
    "这是常见附件类型的列表。",
    "Я прилагаю усилия.",
]


@pytest.mark.parametrize("sentence", ATTACHMENT_SENTENCES)
def test_sentence_about_an_attached_file_warns_without_one(sentence: str) -> None:
    warning = _attachment_reference_without_attachments_warning(f"Hi.\n\n{sentence}\n")
    assert warning is not None
    assert warning["code"] == "attachment_reference_without_attachments"


@pytest.mark.parametrize("sentence", NO_ATTACHMENT_SENTENCES)
def test_sentence_about_an_appendix_does_not_warn(sentence: str) -> None:
    assert _attachment_reference_without_attachments_warning(sentence) is None


# --- Cleanup options ----------------------------------------------------------


@pytest.mark.parametrize("name", sorted(ALL_FORMS))
def test_lead_lines_of_every_form_are_counted(name: str) -> None:
    line = ALL_FORMS[name][0]
    assert attribution_lead_lines([*line.split("\n"), "", "> Earlier question?"]) == line.count("\n") + 1


@pytest.mark.parametrize("label", DISCLAIMER_LABELS)
def test_disclaimer_labels_are_literal_text(label: str) -> None:
    assert label == label.strip()
    assert not set(label) & set(".*+?[](){}|\\^$")


# --- Examples in fenced code ---------------------------------------------------

GERMAN_BLOCK = "Von: Jan\nGesendet: Donnerstag, 5. März 2026 10:30\nAn: Bob\nBetreff: Plan"
FENCED_EXAMPLES = {
    "nl_attribution": "Op 5 maart 2026 om 10:30 schreef Jan:",
    "de_outlook": GERMAN_BLOCK,
    "de_outlook_three_fields": "Von: Jan\nGesendet: Donnerstag, 5. März 2026 10:30\nAn: Bob",
    "it_separator": "-----Messaggio originale-----\nDa: Jan\nInviato: 05/03/2026 10:30\nA: Bob",
    "attribution_above_a_quote": "Op 5 maart 2026 schreef Jan:\n> question",
    "forward": "---------- Forwarded message ---------\nFrom: Jan\nSubject: Plan",
    **{f"{locale}_attribution": line for locale, (line, _date) in ATTRIBUTIONS.items()},
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("opener, closer", [("~~~", "~~~"), ("```", "```"), ("```text", "````"), ("  ~~~", " ~~~")])
@pytest.mark.parametrize("name", sorted(FENCED_EXAMPLES))
def test_header_in_a_closed_fence_is_code(name: str, opener: str, closer: str, mode: ThreadMode) -> None:
    text = f"Answer\n{opener}\n{FENCED_EXAMPLES[name]}\n{closer}\nKeep this"

    assert [(zone.kind, zone.content) for zone in _zones(text, mode)] == [(ZoneKind.BODY, text)]


@pytest.mark.parametrize("name", ["nl_attribution", "de_outlook"])
def test_fenced_header_survives_a_conversion(name: str, tmp_path: Path) -> None:
    text = f"Answer\n~~~\n{FENCED_EXAMPLES[name]}\n~~~\nKeep this"

    assert _convert(text, "plain", tmp_path)[1] == text


@pytest.mark.parametrize("name", sorted({*FENCED_EXAMPLES} - {"forward"}))
def test_history_still_starts_at_the_same_header_below_the_fence(name: str) -> None:
    example = FENCED_EXAMPLES[name]
    authored = f"Answer\n~~~\n{example}\n~~~\nKeep this"

    zones = _zones(f"{authored}\n\n{example}\n> Earlier question?")

    assert (zones[0].kind, zones[0].content) == (ZoneKind.BODY, authored)
    assert [zone.kind for zone in zones[1:]] == [ZoneKind.QUOTED]


def test_fenced_header_in_history_starts_no_further_message() -> None:
    example = FENCED_EXAMPLES["nl_attribution"]
    for header in (ATTRIBUTIONS["de"][0], f"-----Ursprüngliche Nachricht-----\n{GERMAN_BLOCK}"):
        zones = _zones(f"Answer\n\n{header}\n\nEarlier\n~~~\n{example}\n~~~\nlast")
        assert [zone.kind for zone in zones] == [ZoneKind.BODY, ZoneKind.QUOTED]
        assert zones[1].content.endswith(f"Earlier\n~~~\n{example}\n~~~\nlast")


def test_unclosed_fence_hides_no_header() -> None:
    zones = _zones(f"Answer\n~~~\ncode\n\n{ATTRIBUTIONS['nl'][0]}\n> Earlier question?")
    assert zones[0].content == "Answer\n~~~\ncode"
    assert zones[1].kind is ZoneKind.QUOTED


# --- Field labels that are everyday words -------------------------------------

ITINERARIES = [
    "De: Paris\nDate: 5 mars\nÀ: Lyon\nRetour prévu samedi.",
    "De : Paris\nDate : 5 mars\nÀ : Lyon\nCc : Marie\nRetour prévu samedi.",
    "Von: Berlin\nGesendet: gestern\nAn: Lager Hamburg\nBitte prüfen.",
    "From: Paris\nDate: 5 mars\nÀ: Lyon\nRetour prévu samedi.",
    "De:\nParis\nDate:\n5 mars\nÀ:\nLyon\nRetour prévu samedi.",
]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("itinerary", ITINERARIES)
def test_label_lines_without_mail_evidence_stay_authored(itinerary: str, mode: ThreadMode) -> None:
    text = f"Answer\n{itinerary}"
    assert [(zone.kind, zone.content) for zone in _zones(text, mode)] == [(ZoneKind.BODY, text)]


def test_label_lines_without_mail_evidence_stay_in_an_html_body(tmp_path: Path) -> None:
    lines = ["Answer", *ITINERARIES[0].split("\n")]
    _front_matter, body = _convert(f"<p>{'<br>'.join(lines)}</p>", "html", tmp_path)
    assert [line.rstrip(" \\") for line in body.split("\n")] == lines


@pytest.mark.parametrize("block", [
    "De: Jean <jean@example.test>\nDate: jeudi\nÀ: Marie",
    "De: Jean\nDate: jeudi\nÀ: marie@example.test",
    "De: Jean\nDate: jeudi\nÀ: Marie\nCc: eve@example.test",
    "De: Jean\nEnvoyé: 5 mars 10:30\nÀ: Marie",
    "De: Jean\nEnvoyé: 5 mars 2026\nÀ: Marie",
    "De: Jean\nEnvoyé:\n5 mars 2026\nÀ: Marie",
    "De: Jean\nDate: jeudi\nObjet: Plan",
    "**De:** Jean\n**Date:** jeudi\n**À:** Marie",
    "-----Message d'origine-----\nDe: Jean\nDate: jeudi\nÀ: Marie",
    "From: Jean\nDate: Thursday\nTo: Marie",
])
def test_outlook_block_with_mail_evidence_starts_history(block: str) -> None:
    zones = _zones(f"Answer\n\n{block}\n\nEarlier question?")
    assert [zone.kind for zone in zones] == [ZoneKind.BODY, ZoneKind.QUOTED]
    assert zones[0].content == "Answer"


# --- Colon forms ----------------------------------------------------------------


@pytest.mark.parametrize("colon", [":", "："])
@pytest.mark.parametrize("name", sorted(ALL_FORMS))
def test_every_form_ends_in_either_colon(name: str, colon: str) -> None:
    line, sender, date = ALL_FORMS[name]
    line = line[:-1] + colon

    match = parse_attribution_line(f"{line}\nEarlier question?\n")
    assert match is not None
    assert (match.metadata.from_, match.metadata.date) == (sender, date)
    zones = _zones(f"Latest answer.\n\n{line}\n> Earlier question?\n", ThreadMode.STRUCTURED)
    assert [zone.content for zone in zones] == ["Latest answer.", "Earlier question?"]
    assert zones[1].metadata["attribution_from"] == sender
