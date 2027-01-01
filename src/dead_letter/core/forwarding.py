"""Forwarded-message markers shared by the HTML and plain-text segmenters.

Sources for the marker strings (Gmail, Thunderbird/Yahoo, Apple Mail) are
recorded in docs/reference/contracts-core.md under forwarded content.
"""

from __future__ import annotations

import re

# Localized Thunderbird/Yahoo separator labels, written between dash runs.
# Add a locale by appending one entry.
_DASHED_FORWARD_LABELS: tuple[str, ...] = (
    r"Forwarded Message",
    r"Weitergeleitete Nachricht",
    r"Mensaje reenviado",
    r"Message transféré",
    r"Message transmis",
    r"Messaggio inoltrato",
    r"Doorgestuurd bericht",
    r"Mensagem encaminhada",
    r"Mensagem reencaminhada",
    r"Vidarebefordrat meddelande",
    r"Videresendt (?:meddelelse|melding)",
    r"Přeposlaná zpráva",
    r"Továbbított üzenet",
    r"Edelleenlähetetty viesti",
    r"Välitetty viesti / Fwd\.Msg",
    r"Proslijeđena poruka",
    r"Treść przekazanej wiadomości",
    r"Przekazana wiadomość",
    r"Wiadomość przesłana dalej",
    r"Mesaj redirecționat",
    r"Перенаправленное сообщение",
    r"Пересылаемое сообщение",
    r"Переслане повідомлення",
    r"Перенаправлене повідомлення",
    r"Preposlaná správa(?: --- Forwarded Message)?",
    r"İletilen İleti",
    r"İletilmiş Mesaj",
    r"メッセージを転送",
    r"转发的消息",
    r"轉寄郵件",
)

# Localized Apple Mail introductions, each followed by a colon.
# Add a locale by appending one entry.
_APPLE_FORWARD_LABELS: tuple[str, ...] = (
    r"Begin forwarded message",
    r"Anfang der weitergeleiteten Nachricht",
    r"Inicio del mensaje reenviado",
    r"Début du message réexpédié",
    r"Début du message transféré",
    r"Inizio messaggio inoltrato",
    r"Begin doorgestuurd bericht",
    r"Início da mensagem reencaminhada",
    r"Início da mensagem encaminhada",
    r"Začátek přeposílané zprávy",
    r"Start på videresendt besked",
    r"Välitetty viesti alkaa",
    r"Započni proslijeđenu poruku",
    r"Továbbított levél kezdete",
    r"Videresendt melding",
    r"Początek przekazywanej wiadomości",
    r"Începe mesajul redirecționat",
    r"Начало переадресованного сообщения",
    r"Začiatok preposlanej správy",
    r"Vidarebefordrat mejl",
    r"İleti başlangıcı",
    r"Початок листа, що пересилається",
    r"転送されたメッセージ",
    r"下面是被转发的邮件",
    r"開始轉寄郵件",
    r"전달된 메시지 시작",
)

# One regex fragment per client family, each matched case-insensitively as a
# whole line. Both the Gmail ``gmail_quote`` classifier and the plain-text
# splitter use these.
FORWARD_MARKER_PATTERNS: tuple[str, ...] = (
    # Gmail keeps this English separator in every UI language checked.
    r"-{2,}[ \t]*Forwarded message[ \t]*-{2,}",
    r"-{3,10}[ \t]*(?:" + "|".join(_DASHED_FORWARD_LABELS) + r")[ \t]*-{3,10}",
    r"(?:" + "|".join(_APPLE_FORWARD_LABELS) + r")[ \t]?[:：]",
)

_MARKER_ALTERNATION = "|".join(f"(?:{pattern})" for pattern in FORWARD_MARKER_PATTERNS)

# A marker on its own unindented line, optionally behind ``>`` quote markers
# (Apple Mail quotes its plain-text forwards). Match against text passed
# through ``normalize_marker_text``. The quote group is possessive: no marker
# starts with ``>``, a space or a tab, so backtracking into it cannot produce a
# match; making it possessive skips that backtracking on long ``>`` prefixes.
FORWARD_MARKER_RE = re.compile(
    rf"(?im)^(?P<quote>(?:>[ \t]?)++)?(?:{_MARKER_ALTERNATION})[ \t\r]*$"
)

# A header-like line ("From:", "Von:", "De :", "发件人：", "| Subject: |", "**From:**")
# that must follow a plain-text separator, so prose that merely contains a
# separator-shaped line is not split as a forward.
_HEADER_LIKE_LINE_RE = re.compile(
    r"^(?:\|[ \t]*)?\*{0,2}[^\W\d_][\w.-]*(?: [\w.()-]+)?\*{0,2}[ \t\u00a0]?[:\uff1a]"
)
_QUOTE_PREFIX_RE = re.compile(r"^(?:>[ \t]?)+")

# Trailing Markdown hard-break syntax that html_to_markdown emits for ``<br>``.
# Tried only where a run starts, and possessive, so a long run of whitespace
# or backslashes inside a line is scanned once, not once per character.
_HARD_BREAK_RE = re.compile(r"(?<![\s\\])(?:\s|\\)++$")

# Outlook desktop/OWA labels supported by the Exchange MessageHeaders.xml
# resource and independent mail artifacts/reports: en, de, fr, es, nl, it, ja,
# and evidence-backed Simplified Chinese and Russian (От, Отправлено, Кому in
# talon's Windows Mail reply sample). Exclude the erroneous it(OWA)
# Inizio/Fine row and unconfirmed Traditional Chinese Outlook labels.
# Reply-history recognition and forward parsing share these field labels.
OUTLOOK_HEADER_LABELS: dict[str, tuple[str, ...]] = {
    "from": ("From", "Von", "De", "Van", "Da", "差出人", "发件人", "От"),
    "date": (
        "Sent", "Date", "Gesendet", "Envoyé", "Enviado", "Enviado el",
        "Verzonden", "Inviato", "送信日時", "发送时间", "Отправлено",
    ),
    "subject": (
        "Subject", "Betreff", "Objet", "Asunto", "Onderwerp", "Oggetto", "件名", "主题",
    ),
    "to": ("To", "An", "À", "Para", "Aan", "A", "宛先", "收件人", "Кому"),
    "cc": ("Cc", "抄送"),
    "bcc": ("Bcc",),
    "reply-to": ("Reply-To",),
}

# The labels above as reply history reads them. Russian clients label these two
# fields "Тема" and "Копия" (Apple Mail's ru strings; Mail.ru also writes
# "Тема"). The forward table keeps reading them as forwarded content.
OUTLOOK_HISTORY_LABELS: dict[str, tuple[str, ...]] = {
    **OUTLOOK_HEADER_LABELS,
    "subject": (*OUTLOOK_HEADER_LABELS["subject"], "Тема"),
    "cc": (*OUTLOOK_HEADER_LABELS["cc"], "Копия"),
}

# The other localized wording of reply history, one entry per supported locale
# (en, de, fr, es, nl, it, ja, zh-Hans, ru). Each tuple holds regex fragments
# for its callers to anchor: a label alone never marks history or boilerplate.
# Outlook's label between dash runs above a From/Sent block.
OUTLOOK_SEPARATOR_LABELS: tuple[str, ...] = (
    r"Original Message",
    r"Ursprüngliche Nachricht",
    r"Message d['’]origine",
    r"Mensaje original",
    r"Oorspronkelijk bericht",
    r"Messaggio originale",
    r"元のメッセージ",
    r"原始邮件",
    r"Исходное сообщение",
)
# Formal headings of a legal footer. Everyday words such as "Avertissement",
# "Advertencia" or "注意" also head ordinary paragraphs and are left out.
DISCLAIMER_LABELS: tuple[str, ...] = (
    r"Confidentiality notice", r"Disclaimer",
    r"Haftungsausschluss", r"Vertraulichkeitshinweis",
    r"Avis de confidentialité", r"Clause de non-responsabilité",
    r"Aviso de confidencialidad", r"Cláusula de confidencialidad",
    r"Aviso legal", r"Descargo de responsabilidad",
    r"Vertrouwelijkheidsverklaring", r"Vertrouwelijkheidsclausule",
    r"Avviso di riservatezza", r"Clausola di riservatezza", r"Esclusione di responsabilità",
    r"免責事項", r"機密保持に関する注意事項",
    r"免责声明", r"保密声明",
    r"Отказ от ответственности", r"Уведомление о конфиденциальности",
)

# Pieces of localized attribution lines, shared by the reader that finds them
# (``text_conversation``) and the parser that names their sender and date
# (``attribution``). All are bounded.
CLOCK_TIME = r"(?<!\d)(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?(?!:?\d)"
NUMERIC_OR_YEAR_DATE = r"(?<!\d)(?:\d{4}|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4})(?!\d)"
EAST_ASIAN_CLOCK_TIME = r"(?:" + CLOCK_TIME + r"|(?<!\d)\d{1,2}[時时点]\d{1,2}分)"
JAPANESE_MESSAGE_SUFFIX = (
    r"(?:(?:さん|様)?の(?:メッセージ|メール|書き込み)|(?:さん|様)?[はが]書きました)"
)
CHINESE_WROTE = r"写道"
RUSSIAN_WROTE = r"(?:(?:на)?писал(?:\(а\)|а)?|пишет)"
RUSSIAN_DATE = (
    r"(?:(?:пн|вт|ср|чт|пт|сб|вс|понедельник|вторник|сред[ау]|четверг|пятниц[ау]|суббот[ау]|воскресенье)"
    r"\.?,?[^\S\n])?"
    r"(?:\d{1,2}(?:[./-]\d{1,2}[./-]\d{2,4}|[^\S\n][а-я]{3,8}\.?[^\S\n]\d{4}(?:[^\S\n]?г(?:ода|\.)?)?)"
    r"|\d{4}-\d{1,2}-\d{1,2})(?!\d)"
)


def east_asian_timestamp(space: str, *, timed: bool = False) -> str:
    """A Japanese or Chinese date with its optional weekday and clock time.

    ``space`` is the white-space class allowed between the parts; ``timed``
    makes the clock time required.
    """
    gap = space + r"{0,2}"
    return (
        r"\d{4}(?:年" + gap + r"\d{1,2}" + gap + "月" + gap + r"\d{1,2}" + gap + r"日"
        r"|[-/.]\d{1,2}[-/.]\d{1,2})(?!\d)"
        r"(?:" + gap + r"(?:[(（][^()（）\n]{1,4}[)）]|[月火水木金土日]曜日?|(?:周|星期)[一二三四五六日天]))?"
        r"(?:[,，、]?" + gap + r"(?:午前|午後|上午|下午|中午|晚上|早上|凌晨)?" + gap
        + EAST_ASIAN_CLOCK_TIME + r")" + ("" if timed else "?")
    )


# Forwarded-header labels per field, across clients and locales. Sources and
# confidence: docs/reference/contracts-core.md under forwarded content
# (crisp-oss/email-forward-parser fixtures, Thunderbird l10n, Proton
# WebClients locales, mail-parser-reply Outlook tables). Short words such as
# "A", "An", "Da" and "De" are only read inside a header block that follows a
# forward separator. Add a label by appending it to its field.
_FORWARD_HEADER_LABELS: dict[str, tuple[str, ...]] = {
    "from": (
        *OUTLOOK_HEADER_LABELS["from"], "Mittente",
        "送信者", "送信元", "寄件人", "寄件者", "從",
    ),
    "date": (
        *OUTLOOK_HEADER_LABELS["date"], "Datum", "Fecha", "Data",
        "日時", "日付", "日期", "寄件日期",
    ),
    "subject": (
        *OUTLOOK_HEADER_LABELS["subject"], "Sujet", "Assunto", "標題", "主旨",
    ),
    "to": (
        *OUTLOOK_HEADER_LABELS["to"], "Pour", "送信先", "到", "收件者", "至",
    ),
    "cc": (*OUTLOOK_HEADER_LABELS["cc"], "Copie à", "Kopie", "Kopie (CC)", "副本", "참조"),
    "bcc": (*OUTLOOK_HEADER_LABELS["bcc"], "密送", "密件副本"),
    "reply-to": (*OUTLOOK_HEADER_LABELS["reply-to"], "回复给", "回覆給"),
}
_LABEL_FIELDS = {
    label.casefold(): field
    for field, labels in _FORWARD_HEADER_LABELS.items()
    for label in labels
}
# Fields folded into a forward section heading; other header lines stay in
# the forwarded content.
_HEADING_FIELDS = frozenset({"from", "date", "subject"})
# A ``**text**`` / ``__text__`` wrapper, not a delimiter inside a word such as
# ``deploy__prod``. ``_unwrap_emphasis`` applies it without a regex.
_EMPHASIS_DELIMITERS = ("**", "__")
_DOUBLE_ANGLE_RE = re.compile(r"<<([^<>]*)>>")

# A label, optionally bold, then an ASCII or full-width colon; French
# clients put a space or no-break space before the colon ("De :").
_FORWARD_HEADER_LINE_RE = re.compile(
    r"^\*{0,2}(?P<label>"
    + "|".join(re.escape(label) for label in sorted(_LABEL_FIELDS, key=len, reverse=True))
    + r")\*{0,2}[ \t\u00a0]?[:\uff1a]\*{0,2}[ \t\u00a0]*(?P<value>.*)$",
    re.IGNORECASE,
)
_WHITESPACE_RE = re.compile(r"\s+")


def normalize_marker_text(text: str) -> str:
    """Replace no-break spaces with spaces; string length is unchanged."""
    return text.replace("\u00a0", " ")


def is_forward_marker_line(line: str) -> bool:
    """Return True when ``line`` is a forward marker, ignoring hard-break syntax."""
    candidate = _HARD_BREAK_RE.sub("", normalize_marker_text(line).strip())
    # HTML inline emphasis can surround the separator in the Markdown
    # projection. Strip only a balanced outer pair, never internal marks.
    for delimiter in ("**", "__", "*", "_"):
        if candidate.startswith(delimiter) and candidate.endswith(delimiter):
            candidate = candidate[len(delimiter):-len(delimiter)].strip()
            break
    return FORWARD_MARKER_RE.fullmatch(candidate) is not None


def split_forward_marker(text: str) -> tuple[str | None, str]:
    """Split a leading marker line from ``text``.

    Returns ``(marker, rest)``; ``marker`` is None when the first non-empty
    line is not a forward marker.
    """
    stripped = text.lstrip()
    first_line, _, rest = stripped.partition("\n")
    if not is_forward_marker_line(first_line):
        return None, text
    return _HARD_BREAK_RE.sub("", first_line.strip()), rest


def followed_by_header_line(text: str, end: int, *, quoted: bool) -> bool:
    """True when the first non-blank line after ``end`` looks like a header.

    Reads line by line from ``end`` and stops at that line, so a check costs
    only the text up to it, not the rest of ``text``.
    """
    start = end
    while start <= len(text):
        stop = text.find("\n", start)
        if stop == -1:
            stop = len(text)
        line = text[start:stop]
        if quoted:
            line = _QUOTE_PREFIX_RE.sub("", line.lstrip())
        candidate = line.strip()
        if candidate:
            return _HEADER_LIKE_LINE_RE.match(candidate) is not None
        start = stop + 1
    return False


def _is_word_char(char: str) -> bool:
    return char.isalnum() or char == "_"


def _unwrap_emphasis(value: str) -> str:
    r"""Replace each emphasis wrapper in ``value`` with the text inside it.

    Same result as ``re.sub(r"(?<![\w*])(\*\*|__)(?=\S)(.+?)(?<=\S)\1(?![\w*])",
    r"\2", value)``, but linear in the length of ``value``: that pattern scans
    to the end of the line from every unclosed opener, so a long value of
    unclosed ``**`` runs took quadratic time. An opener is closed by the
    nearest closing delimiter on its line, as the lazy group chose.
    """
    if "**" not in value and "__" not in value:
        return value
    length = len(value)

    def boundary(index: int) -> bool:
        return index < 0 or index >= length or not (
            _is_word_char(value[index]) or value[index] == "*"
        )

    # Closing delimiter positions: a non-space character before, no word
    # character or ``*`` after. Each list is read once, front to back.
    closers: dict[str, list[int]] = {
        delimiter: [
            index
            for index in range(1, length - 1)
            if value.startswith(delimiter, index)
            and not value[index - 1].isspace()
            and boundary(index + 2)
        ]
        for delimiter in _EMPHASIS_DELIMITERS
    }
    next_closer: dict[str, int] = dict.fromkeys(_EMPHASIS_DELIMITERS, 0)
    parts: list[str] = []
    copied = 0
    index = 0
    line_end = -1
    while index < length - 2:
        delimiter = value[index:index + 2]
        if (
            delimiter not in closers
            or not boundary(index - 1)
            or value[index + 2].isspace()
        ):
            index += 1
            continue
        if line_end < index + 2:
            line_end = value.find("\n", index + 2)
            if line_end == -1:
                line_end = length
        positions = closers[delimiter]
        cursor = next_closer[delimiter]
        while cursor < len(positions) and positions[cursor] < index + 3:
            cursor += 1
        next_closer[delimiter] = cursor
        if cursor == len(positions) or positions[cursor] >= line_end:
            index += 1
            continue
        close = positions[cursor]
        parts.append(value[copied:index])
        parts.append(value[index + 2:close])
        index = copied = close + 2
    parts.append(value[copied:])
    return "".join(parts)


def _clean_text(value: str, *, markdown: bool) -> str:
    """Unwrap Markdown emphasis from a parsed heading field.

    Plain-text values keep literal ``**``/``__``: the header line is removed
    from the section body, so the heading is the only copy of the value.
    """
    if markdown:
        value = _unwrap_emphasis(value)
    return _WHITESPACE_RE.sub(" ", value).strip()


def _clean_sender(value: str, *, markdown: bool) -> str:
    """Unwrap Markdown emphasis and doubled angle brackets from a parsed sender."""
    if markdown:
        value = _DOUBLE_ANGLE_RE.sub(r"<\1>", value)
    return _clean_text(value, markdown=markdown)


def parse_forward_headers(
    text: str, *, markdown: bool = True
) -> tuple[dict[str, str], str] | None:
    """Parse the header block at the top of a forward.

    The block is the run of header lines before the first blank line; in the
    Apple Mail layout (bold labels, blank-separated) it runs to the first
    line that is not a bold-label header instead. The first From, Date (or Sent) and Subject lines
    become ``fields`` for the section heading and are removed from ``rest``;
    To/Cc/Bcc/Reply-To and repeated labels stay in ``rest``. Returns None
    when no From line is found, so the caller keeps the text unchanged.
    ``markdown`` is False for plain-text sources, whose values stay literal.
    """
    lines = text.split("\n")
    fields: dict[str, str] = {}
    consumed: set[int] = set()
    apple_layout: bool | None = None
    end = len(lines)
    for index, line in enumerate(lines):
        candidate = _HARD_BREAK_RE.sub("", line.strip())
        if not candidate:
            if apple_layout is None or apple_layout:
                continue
            end = index
            break
        match = _FORWARD_HEADER_LINE_RE.match(candidate)
        if apple_layout and not candidate.startswith("**"):
            # Apple Mail header labels are bold; a plain "Date: ..." line
            # after them is forwarded body text.
            match = None
        if match is None:
            end = index
            break
        if apple_layout is None:
            apple_layout = candidate.startswith("**")
        field = _LABEL_FIELDS.get(match.group("label").casefold())
        key = field if field in _HEADING_FIELDS else None
        value = _WHITESPACE_RE.sub(" ", match.group("value")).strip()
        if key is not None and value and key not in fields:
            fields[key] = value
            consumed.add(index)
    if "from" not in fields:
        return None
    fields["from"] = _clean_sender(fields["from"], markdown=markdown)
    if "subject" in fields:
        fields["subject"] = _clean_text(fields["subject"], markdown=markdown)
    kept = [
        line
        for index, line in enumerate(lines[:end])
        if index not in consumed and (line.strip() or not apple_layout)
    ]
    if apple_layout and kept:
        kept.append("")
    return fields, "\n".join([*kept, *lines[end:]]).strip("\n")
