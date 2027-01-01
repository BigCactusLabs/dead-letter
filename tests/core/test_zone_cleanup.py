"""Tests for the cleanup options that act on typed conversation zones."""

from __future__ import annotations

import pytest

from dead_letter.core.types import ConversationZone, ConvertOptions, ZoneKind
from dead_letter.core.zone_cleanup import cleanup_zones

ALICE = "Alice <alice@example.test>"
ATTRIBUTIONS = [
    f"On Thu, Mar 5, 2026 at 10:23 AM {ALICE} wrote:",
    f"Am 05.03.2026 um 10:23 schrieb {ALICE}:",
    f"Le 5 mars 2026 à 10:23, {ALICE} a écrit :",
    f"El 5 mar 2026 a las 10:23, {ALICE} escribió:",
    f"Op 5 mrt 2026 om 10:23 schreef {ALICE}:",
    f"Op 5 mrt 2026, om 10:23 heeft {ALICE} het volgende geschreven:",
    f"Il giorno 5 mar 2026, alle ore 10:23, {ALICE} ha scritto:",
    f"2026年3月5日(木) 10:23 {ALICE}:",
    "2026年3月5日 10:23 Aliceのメッセージ：",
    f"在 2026年3月5日 10:23，{ALICE} 写道：",
    f"{ALICE} 于2026年3月5日周四 10:23写道：",
    f"5 марта 2026 г., в 10:23, {ALICE} написал(а):",
]
WRAPPED = [
    "On Thu, Mar 5, 2026 at 10:23 AM Alice\n<alice@example.test> wrote:",
    "Am Do., 5. März 2026 um 10:23 Uhr schrieb Alice <\nalice@example.test>:",
    f"Le jeu. 5 mars 2026 à 10:23, {ALICE}\na écrit :",
    f"Il giorno gio 5 mar 2026 alle ore 10:23 {ALICE}\nha scritto:",
    "2026年3月5日(木) 10:23 Alice\n<alice@example.test>:",
    f"{ALICE} 于2026年3月5日周四\n10:23写道：",
]
# One disclaimer heading per locale, and the languages with several.
DISCLAIMERS = [
    "Disclaimer", "CONFIDENTIALITY NOTICE", "Haftungsausschluss", "Vertraulichkeitshinweis",
    "Avis de confidentialité", "Aviso de confidencialidad", "AVISO LEGAL", "Vertrouwelijkheidsverklaring",
    "Avviso di riservatezza", "免責事項", "免责声明", "保密声明", "Отказ от ответственности",
    "УВЕДОМЛЕНИЕ О КОНФИДЕНЦИАЛЬНОСТИ",
]


def _clean(content: str, *, kind: ZoneKind = ZoneKind.QUOTED, source_kind: str = "plain", **options: bool) -> str:
    zone = ConversationZone(kind=kind, content=content, source_kind=source_kind, confidence=0.8)
    cleaned = cleanup_zones([zone], ConvertOptions(**options))
    return "\n".join(zone.content for zone in cleaned)


@pytest.mark.parametrize("source_kind", ["plain", "html"])
@pytest.mark.parametrize("line", ATTRIBUTIONS)
def test_strip_quoted_headers_removes_the_attribution_line(line: str, source_kind: str) -> None:
    content = f"{line}\n> Earlier.\n> Second line."

    assert _clean(content, source_kind=source_kind, strip_quoted_headers=True) == "> Earlier.\n> Second line."
    assert _clean(content, source_kind=source_kind) == content


@pytest.mark.parametrize("lines", WRAPPED)
def test_strip_quoted_headers_removes_a_wrapped_attribution_whole(lines: str) -> None:
    assert _clean(f"{lines}\n> Earlier.", strip_quoted_headers=True) == "> Earlier."


def test_strip_quoted_headers_reads_past_a_markdown_hard_break() -> None:
    content = f"{ATTRIBUTIONS[1]}  \nEarlier."
    assert _clean(content, source_kind="html", strip_quoted_headers=True) == "Earlier."


@pytest.mark.parametrize("content", [
    "Le client, Jean a écrit :\nEarlier.",
    "Am Montag schrieb Max:\nEarlier.",
    "Op maandag schreef Jan:\nEarlier.",
    "Il cliente ha scritto:\nEarlier.",
    "2026年3月5日(木) 10:23 会議の議題：\n資料の確認",
    "他在信中写道：\nEarlier.",
    "Он написал:\nEarlier.",
    f"Kurz vorab:\n{ATTRIBUTIONS[1]}\nEarlier.",
    f"Von: {ALICE}\nGesendet: Mittwoch\nAn: Bob\nBetreff: Plan\n\nEarlier.",
    "Am 5. März schrieb Max einen Brief,\nund er endete so:\nEarlier.",
])
def test_strip_quoted_headers_keeps_text_that_is_no_attribution_line(content: str) -> None:
    assert _clean(content, strip_quoted_headers=True) == content


def test_strip_quoted_headers_leaves_body_zones_alone() -> None:
    content = f"{ATTRIBUTIONS[1]}\nText."
    assert _clean(content, kind=ZoneKind.BODY, strip_quoted_headers=True) == content


@pytest.mark.parametrize("ending", ["\nDo not share.", ": do not share.", " ： do not share.", "\u00a0: do not share.", ""])
@pytest.mark.parametrize("label", DISCLAIMERS)
def test_strip_disclaimers_removes_a_labelled_footer(label: str, ending: str) -> None:
    content = f"Authored text.\n\n{label}{ending}"

    assert _clean(content, kind=ZoneKind.BODY, strip_disclaimers=True) == "Authored text."
    assert _clean(content, kind=ZoneKind.BODY) == content


@pytest.mark.parametrize("line", [
    "{label} is discussed in section 2.",
    "{label}、次の段落を参照。",
    "{label}的内容请见下文。",
    "See {label}: the text is below.",
    "- {label}",
])
@pytest.mark.parametrize("label", DISCLAIMERS)
def test_strip_disclaimers_keeps_sentences_with_the_label(label: str, line: str) -> None:
    content = f"Authored text.\n{line.format(label=label)}\nMore text."
    assert _clean(content, kind=ZoneKind.BODY, strip_disclaimers=True) == content


@pytest.mark.parametrize("label", ["Avertissement", "Advertencia", "Achtung", "Attenzione", "注意", "Внимание"])
def test_strip_disclaimers_keeps_everyday_warning_headings(label: str) -> None:
    content = f"Authored text.\n\n{label}:\nMore text."
    assert _clean(content, kind=ZoneKind.BODY, strip_disclaimers=True) == content


def test_strip_disclaimers_ignores_a_localized_label_in_fenced_code() -> None:
    content = "Text.\n\n```\n免責事項：\n```\n\nAfter."
    assert _clean(content, kind=ZoneKind.BODY, strip_disclaimers=True) == content


FENCED_FORWARD = "Example\n{fence}\n---------- Forwarded message ---------\nFrom: A\n{label}\n{fence}\nKeep this"


@pytest.mark.parametrize("quote", ["", "> "])
@pytest.mark.parametrize("fence", ["~~~", "```"])
@pytest.mark.parametrize("label", ["免責事項：sample", "Disclaimer: sample", "-- \nBob"])
def test_forward_example_in_a_closed_fence_does_not_split_it(label: str, fence: str, quote: str) -> None:
    content = FENCED_FORWARD.format(fence=fence, label=label)
    content = content.replace("\n-----", f"\n{quote}-----")
    for text in (content, f"{content}\n{fence}\ncode\n{fence}\nEnd"):
        assert _clean(text, kind=ZoneKind.BODY, strip_disclaimers=True, strip_signatures=True) == text


def test_forward_below_a_fenced_example_still_bounds_a_signature() -> None:
    example = FENCED_FORWARD.format(fence="~~~", label="免責事項：sample")
    forward = "---------- Forwarded message ---------\nFrom: B\n\nText"
    content = f"{example}\n-- \nBob\n\n{forward}"
    assert _clean(content, kind=ZoneKind.BODY, strip_signatures=True) == f"{example}\n\n{forward}"


@pytest.mark.parametrize("line", ATTRIBUTIONS)
def test_strip_quoted_headers_reads_a_full_width_colon(line: str) -> None:
    assert _clean(f"{line[:-1]}：\n> Earlier.", strip_quoted_headers=True) == "> Earlier."
