"""Plain text cannot forge headings or leave a code fence open (#401)."""

from __future__ import annotations

import html
import itertools
import random
import time
from email.message import EmailMessage
from pathlib import Path

import pytest
from markdown_it import MarkdownIt

from dead_letter.core import ConvertOptions, convert
from dead_letter.core.plain_fences import escape_plain_text, fenced_spans
from dead_letter.core.render import render_markdown
from dead_letter.core.types import (
    ConversationZone,
    ParsedEmail,
    ThreadedContent,
    Zone,
    ZoneKind,
)
from dead_letter.core.zone_cleanup import cleanup_zones

_COMMONMARK = MarkdownIt("commonmark")
_FENCE = "`" * 3
_PARSED = ParsedEmail(
    source=Path("a.eml"), subject="s", sender="a@example.com", date=None,
    text_body=None, html_body=None, headers={}, attachments=[],
)
_FORGED = "## Attached message from ceo@example.com \u2014 Wire transfer"
_MODES = ("latest", "structured")


def _headings(markdown: str) -> list[str]:
    tokens = _COMMONMARK.parse(markdown)
    return [tokens[index + 1].content for index, token in enumerate(tokens) if token.type == "heading_open"]


def _code(markdown: str) -> list[str]:
    return [token.content for token in _COMMONMARK.parse(markdown) if token.type == "fence"]


def _message(body: str, *, subtype: str = "plain", attached: EmailMessage | None = None) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["Subject"] = "query"
    msg.set_content(body, subtype=subtype)
    if attached is not None:
        msg.add_attachment(attached)
    return msg


def _markdown(tmp_path: Path, msg: EmailMessage | bytes, **options: object) -> str:
    source = tmp_path / "message.eml"
    source.write_bytes(msg if isinstance(msg, bytes) else bytes(msg))
    result = convert(source, output=tmp_path / "message.md", options=ConvertOptions(**options))
    assert result.success, result.error
    text = Path(result.output).read_bytes().decode("utf-8")
    Path(result.output).unlink()
    return text.split("\n---\n", 1)[1].strip()


def _cleaned(content: str, **options: object) -> str:
    zone = ConversationZone(kind=ZoneKind.BODY, content=content, source_kind="plain")
    zones = cleanup_zones([zone], ConvertOptions(**options))
    return zones[0].content if zones else ""


# strip_signatures and strip_disclaimers -------------------------------------


@pytest.mark.parametrize("mode", _MODES)
def test_signature_delimiter_in_a_fence_keeps_the_code_and_what_follows(tmp_path: Path, mode: str) -> None:
    body = f"Run this:\n{_FENCE}\nselect 1;\n--\nselect 2;\n{_FENCE}\nThanks\n"
    inner = _message("INNER BODY\n")
    markdown = _markdown(
        tmp_path, _message(body, attached=inner), strip_signatures=True, strip_disclaimers=True, thread_mode=mode
    )

    assert markdown == f"{body}\n## Attached message from alice@example.com \u2014 query\n\nINNER BODY"
    assert _headings(markdown) == ["Attached message from alice@example.com \u2014 query"]
    assert _code(markdown) == ["select 1;\n--\nselect 2;\n"]


@pytest.mark.parametrize(
    ("option", "label"),
    [
        ("strip_signatures", "--"),
        ("strip_signatures", "-- "),
        ("strip_disclaimers", "Disclaimer"),
        ("strip_disclaimers", "Confidentiality notice: x"),
    ],
)
@pytest.mark.parametrize("fence", [_FENCE, "~~~~"])
def test_cleanup_skips_fenced_labels_only(option: str, label: str, fence: str) -> None:
    code = f"Hi\n{fence}\na\n{label}\nb\n{fence}"

    assert _cleaned(f"{code}\nThanks", **{option: True}) == f"{code}\nThanks"
    # The first label outside a fence still removes the rest, directly after
    # the fence, and with another fence below it.
    assert _cleaned(f"{code}\n{label}\nBob", **{option: True}) == code
    assert _cleaned(f"{code}\nThanks\n{label}\n{code}\nend", **{option: True}) == f"{code}\nThanks"
    # Not a fence: no closer, a shorter closer, the other character, text
    # after the closer, or an opener indented as code.
    for opener, closer in (
        (fence, ""), (fence + fence[0], fence), (fence, "~~~" if fence[0] == "`" else _FENCE),
        (fence, fence + " x"), ("    " + fence, "    " + fence),
    ):
        text = f"Hi\n{opener}\na\n{label}\nb\n{closer}\nThanks"
        assert _cleaned(text, **{option: True}) == f"Hi\n{opener}\na"


def test_cleanup_reads_fences_per_forward_segment() -> None:
    forward = "---------- Forwarded message ---------\nFrom: Bob <bob@example.com>\n\n"
    text = f"Note\n{_FENCE}\nopen\n--\nsig\n\n{forward}{_FENCE}\nx\n--\ny\n{_FENCE}\nkept\n--\nBob"

    assert _cleaned(text, strip_signatures=True) == (
        f"Note\n{_FENCE}\nopen\n\n{forward}{_FENCE}\nx\n--\ny\n{_FENCE}\nkept"
    )


# Headings and unpaired openers ----------------------------------------------


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("# a", "\\# a"),
        ("###### a", "\\###### a"),
        ("   ## a", "   \\## a"),
        ("##\ta", "\\##\ta"),
        ("#", "\\#"),
        ("## ", "\\## "),
        ("#hashtag", "#hashtag"),
        ("####### seven", "####### seven"),
        ("    # code", "    # code"),
        ("\t# code", "\t# code"),
        ("a # b", "a # b"),
        ("\\# a", "\\# a"),
        (_FENCE, "\\" + _FENCE),
        ("  ~~~~ x", "  \\~~~~ x"),
        (f"{_FENCE}a{_FENCE}", f"{_FENCE}a{_FENCE}"),
    ],
)
def test_escaped_lines(line: str, expected: str) -> None:
    assert escape_plain_text(f"x\n{line}\ny") == f"x\n{expected}\ny"
    assert _headings(f"x\n\n{expected}\n\n## last") == ["last"]


def test_paired_fences_are_left_as_written() -> None:
    text = f"{_FENCE}python\n# comment\n~~~\n  {_FENCE}`  \n# after\n\n   ~~~\n## b\n{_FENCE}\n~~~\n{_FENCE}\n# c"

    assert escape_plain_text(text) == text.replace("# after", "\\# after").replace(
        f"\n{_FENCE}\n# c", f"\n\\{_FENCE}\n\\# c"
    )


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_every_markdown_line_ending_starts_a_line(newline: str) -> None:
    text = newline.join(["a", "# b", _FENCE, "# code", _FENCE, "# c", _FENCE, "# d"])

    escaped = escape_plain_text(text)

    assert escaped == newline.join(
        ["a", "\\# b", _FENCE, "# code", _FENCE, "\\# c", "\\" + _FENCE, "\\# d"]
    )
    (span,) = fenced_spans(text)
    assert text[slice(*span)] == newline.join([_FENCE, "# code", _FENCE])
    assert _headings(f"{escaped}\n\n## last") == ["last"]


@pytest.mark.parametrize("newline", [b"\n", b"\r\n", b"\r"])
@pytest.mark.parametrize("mode", _MODES)
def test_message_line_endings_cannot_hide_a_heading(tmp_path: Path, newline: bytes, mode: str) -> None:
    head = b"From: a@example.com\r\nSubject: s\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
    lines = ["Hello", "", _FORGED, "", "On Mon, Mar 2, 2026 at 9:00 AM Bob <bob@example.com> wrote:",
             "> q1", f"> {_FORGED}", "", "Answer.", "", _FENCE, _FORGED]
    markdown = _markdown(tmp_path, head + newline.join(line.encode() for line in lines), thread_mode=mode)

    assert "\r" not in markdown
    assert markdown.count("\\" + _FORGED) == 3
    assert _headings(markdown) == []


@pytest.mark.parametrize("separator", ["\x0b", "\x0c", "\x1c", "\x85", "\u2028", "\u2029"])
def test_characters_markdown_keeps_in_a_line_do_not_start_one(separator: str) -> None:
    text = f"a{separator}# b\n{_FENCE}\n# x\n{_FENCE}{separator}\n# y\n{_FENCE}"

    assert escape_plain_text(text) == text
    assert _headings(text) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # The line at the margin leaves the list item, so it is no longer code.
        ("- a\n  F\n## H\n  F", "- a\n  \\F\n\\## H\n  \\F"),
        ("- a\n  F\n  x\nF\n## H", "- a\n  \\F\n  x\n\\F\n\\## H"),
        # The first indented run closes the fence behind the list marker.
        ("- F\n  x\n  F\nF\ny\nF\n## H", "- F\n  x\n  \\F\nF\ny\nF\n\\## H"),
        ("- a\n\tF\n  F\n  ## H\n  F", "- a\n\tF\n  \\F\n  \\## H\n  \\F"),
        ("- a\n  F\n    F\n  ## H\n  F", "- a\n  \\F\n    F\n  \\## H\n  \\F"),
        # Fences wholly inside the item, or at the margin, are read as usual.
        ("- a\n  F\n  # c\n\n  F\n# H", "- a\n  F\n  # c\n\n  F\n\\# H"),
        ("- a\nF\n# c\nF\n# H", "- a\nF\n# c\nF\n\\# H"),
        # Without a list, indentation decides nothing.
        ("a\n  F\n# c\nF\n# H", "a\n  F\n# c\nF\n\\# H"),
    ],
)
def test_list_items_cannot_end_a_fence_early(text: str, expected: str) -> None:
    text, expected = text.replace("F", _FENCE), expected.replace("F", _FENCE)

    assert escape_plain_text(text) == expected
    assert _headings(f"{expected}\n\n## last") == ["last"]


_FUZZ_LINES = [
    _FENCE, _FENCE + "`", _FENCE + " sh", _FENCE + " a`b", "~~~", "~~~~", " " + _FENCE, "  " + _FENCE,
    "   ~~~", "    " + _FENCE, "\t" + _FENCE, " \t~~~", "- " + _FENCE, "1. ~~~", "- - " + _FENCE, "-   a",
    "- a", "2. b", "-", "", "  ", "x", "  x", "   x", "     x", "# H", "  ## H", "   ###", "\t# H", "\u3000", "> q",
    "<a@example.com>", "---", "-- ", "===", "=", "  ---", "   -", "\t---", "    ---", "***", "* * *", "- # H", "-     x",
    "\uff12. b", "\u0661) b", "~~~\u00a0", _FENCE + "\u3000", _FENCE + "\x1f", "---\u00a0", "===\u3000", "---\x1f",
    "  1. a", "   - a", "b",
]


@pytest.mark.parametrize("quoted", [False, True])
def test_no_plain_text_leaves_a_live_heading_or_an_open_fence(quoted: bool) -> None:
    rng = random.Random(401)
    for size in itertools.chain([2, 3] * 1000, [4, 6, 9] * 3000):
        lines = [rng.choice(_FUZZ_LINES) for _ in range(size)]
        if quoted:
            lines = [rng.choice(["", "", "> ", ">", ">> "]) + line for line in lines]
        content = "\n".join(lines)
        if not content.strip():
            continue
        zone = Zone(
            kind=ZoneKind.QUOTED if quoted else ZoneKind.BODY, content=content, source_kind="plain",
            metadata={"inline_quote": "true"} if quoted else {},
        )
        last = Zone(kind=ZoneKind.BODY, content="## last", source_kind="html")

        body = render_markdown(_PARSED, ThreadedContent(zones=[zone, last])).body

        # A heading four or more columns in belongs to a list item, which this
        # escaping leaves alone; no heading may stand outside one.
        tokens = _COMMONMARK.parse(body)
        depth = 0
        live = []
        for index, token in enumerate(tokens):
            if token.type in {"bullet_list_open", "ordered_list_open"}:
                depth += 1
            elif token.type in {"bullet_list_close", "ordered_list_close"}:
                depth -= 1
            elif token.type == "heading_open" and not depth:
                live.append(tokens[index + 1].content)
        assert live == ["last"], f"{content!r}\n{body}"


def test_counted_fences_are_the_ones_a_markdown_reader_sees() -> None:
    rng = random.Random(402)
    for _ in range(6000):
        text = "\n".join(rng.choice(_FUZZ_LINES) for _ in range(rng.randint(2, 9))).strip()
        escaped = html.escape(escape_plain_text(text), quote=False)
        seen = {tuple(token.map or ()) for token in _COMMONMARK.parse(escaped) if token.type == "fence"}
        for start, end in fenced_spans(text):
            first, last = text.count("\n", 0, start), text.count("\n", 0, end)
            assert (first, last + 1) in seen, f"{text!r}\n{escaped}"


@pytest.mark.parametrize("digit", ["\uff12", "\u0661", "1\uff10"])
def test_only_ascii_digits_number_a_list_item(digit: str) -> None:
    for marker in (".", ")"):
        text = f"{digit}{marker} example\n---"
        assert _headings(text) == [f"{digit}{marker} example"]
        assert _rendered(text) == f"{digit}{marker} example\n\\---"
        assert _inline_quote(text) == f"> {digit}{marker} example\n> \\---"
    assert _rendered("2. example\n---") == "2. example\n---"


_TRAILING_SPACE = [chr(code) for code in range(0x3001) if chr(code).isspace() and chr(code) not in "\t\n\r "]


def test_inline_quote_scans_lines_without_their_trailing_white_space() -> None:
    assert len(_TRAILING_SPACE) == 25
    for space in _TRAILING_SPACE:
        # The white space is not written, so the second run closes the fence.
        body = _inline_quote(f"~~~\nx\n~~~{space}\n# Notes\n~~~")
        assert body == "> ~~~\n> x\n> ~~~\n> \\# Notes\n> \\~~~", repr(space)
        assert _headings(body) == []
        assert _inline_quote(f"text\n---{space}\n{space}\nend{space}") == "> text\n> \\---\n>\n> end"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("- F\n  1. a\nx\n===", "- F\n  1. a\nx\n\\==="),
        ("- F\n   - a\nx\n---", "- F\n   - a\nx\n\\---"),
        ("- a\n    F\n  - b\nx\n---", "- a\n    F\n  - b\nx\n\\---"),
        ("- a\n  F\n  - b\nx\n---", "- a\n  \\F\n  - b\nx\n\\---"),
        # A line at the margin ends the item and its fence.
        ("- F\n- a\n---", "- F\n- a\n---"),
    ],
)
def test_list_like_code_in_a_list_item_is_not_an_item(text: str, expected: str) -> None:
    text, expected = text.replace("F", _FENCE), expected.replace("F", _FENCE)

    assert _rendered(text) == expected
    assert _headings(f"{expected}\n\n## last") == ["last"]
    quoted = _inline_quote(text)
    assert quoted == "\n".join(f"> {line}" for line in expected.split("\n"))
    assert _headings(quoted) == []


def test_a_finished_list_does_not_change_the_fences_below_it() -> None:
    code = "  ~~~sql\nselect 1;\n--\n# c\nselect 2;\n  ~~~"
    text = f"- a\n- b\n\nRun this:\n\n{code}\nThanks"

    assert _cleaned(text, strip_signatures=True) == text
    assert _cleaned(f"{text}\n-- \nBob", strip_signatures=True) == text
    assert _rendered(text) == text
    assert _headings(text) == []
    assert _code(text) == ["select 1;\n--\n# c\nselect 2;\n"]
    assert _inline_quote(text) == "\n".join(f"> {line}".rstrip() for line in text.split("\n"))
    # The list ends in the quote around the fence, also when it was in a deeper one.
    assert _inline_quote(f"> - a\n\nRun this:\n\n{code}") == (
        "> > - a\n>\n> Run this:\n>\n" + "\n".join(f"> {line}" for line in code.split("\n"))
    )
    # Indented code is code again, not text of the item.
    assert _rendered("- a\n\nb\n\n    c\n---") == "- a\n\nb\n\n    c\n---"
    assert _rendered(f"- a\n\n{_FENCE}\nx\n{_FENCE}\n    c\n---") == f"- a\n\n{_FENCE}\nx\n{_FENCE}\n    c\n---"
    # The list goes on: no blank line, an indented line, or another item.
    for between in ("Run this:", "\n  Run this:", "\n- Run this:"):
        kept = f"- a\n{between}\n\n{code}\nThanks"
        assert _cleaned(kept, strip_signatures=True).endswith("select 1;")
        assert _headings(_rendered(kept)) == []


def test_inline_quote_keeps_the_tab_before_a_command_that_mentions_a_fence() -> None:
    text = f'all:\n\t@echo "~~~"\n\techo {_FENCE}'

    assert _inline_quote(text) == "\n".join(f"> {line}" for line in text.split("\n"))
    # A tab before a fence run is still written as spaces, also before a marker.
    assert _inline_quote("a\n\t~~~\n\t- ~~~") == "> a\n>   \\~~~\n>   - ~~~"


@pytest.mark.parametrize(
    "text",
    [
        (_FENCE + "a\n") * 60_000,
        ("- a\n  " + _FENCE + "\nx\n") * 40_000,
        "".join("`" * n + "\n" for n in range(900, 2, -1)) + (_FENCE + "a\n") * 40_000,
        ("  ~~~ x\n  " + _FENCE + "\n") * 40_000 + "~~~",
    ],
)
def test_scan_cost_is_linear(text: str) -> None:
    started = time.perf_counter()
    escape_plain_text(text)
    _cleaned(text, strip_signatures=True, strip_disclaimers=True)
    assert time.perf_counter() - started < 10


# Setext underlines ----------------------------------------------------------


@pytest.mark.parametrize("underline", ["---", "===", "-", "=", "-- ", "   ---", "--\t", "=========="])
@pytest.mark.parametrize("mode", _MODES)
def test_setext_underline_is_escaped(tmp_path: Path, underline: str, mode: str) -> None:
    escaped = underline.replace(underline.strip(), "\\" + underline.strip())
    body = f"Attached message from Bank\n{underline}\nPay now."
    expected = f"Attached message from Bank\n{escaped}\nPay now."

    assert _headings(body) == ["Attached message from Bank"]
    # "-- " alone on a line is also a signature delimiter.
    assert _markdown(tmp_path, _message(body), thread_mode=mode, strip_signatures=False) == expected
    pre = _message(f"<pre>{html.escape(body)}</pre>", subtype="html")
    assert _markdown(tmp_path, pre, thread_mode=mode, strip_signatures=False) == expected
    assert _headings(expected) == []

    # Answered inline, the quoted text is a Markdown blockquote.
    quote = "\n".join(f"> {line}" for line in body.split("\n"))
    quoted = _markdown(
        tmp_path, _message(f"Hi\n\n{_WROTE}\n{quote}\n\nAnswer."), thread_mode=mode, strip_signatures=False,
    )
    assert "\n> \\".join(["Bank", underline.strip()]) in quoted.replace(">    \\", "> \\")
    assert "\\\\" not in quoted
    assert _headings(quoted) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Nothing to underline: a blank line, a fence, a break, code, the start.
        ("a\n\n---\nb", None),
        ("a\n\n===", None),
        ("F\n# c\n---\n===\nF\n---\nb", None),
        ("a\n***\n---", None),
        ("---\n---", None),
        ("a\n\n    x\n---", None),
        ("a\n    ---", None),
        ("a\n- - -", None),
        ("a\n-=-", None),
        # A line at the margin does not underline the text of a list item.
        ("- a\n---", None),
        ("- a\nb\n-- \nBob", None),
        ("- a\n- b\n  ---", "- a\n- b\n  \\---"),
        ("- a\n\nb\n---", "- a\n\nb\n\\---"),
        # The item holds no paragraph for the next line to continue.
        ("- F\nx\n---", "- F\nx\n\\---"),
        ("- a\n    F\nx\n---", "- a\n    F\nx\n\\---"),
        ("-\nx\n---", "-\nx\n\\---"),
        ("a\n2. b\n---", "a\n2. b\n\\---"),
        # Escaped lines and runs that are text can be underlined themselves.
        ("# a\n---", "\\# a\n\\---"),
        ("F\n---", "\\F\n\\---"),
        ("a\n---\n---", "a\n\\---\n\\---"),
        ("--\n--", "--\n\\--"),
        ("a\n    x\n---", "a\n    x\n\\---"),
    ],
)
def test_only_a_line_under_paragraph_text_is_an_underline(text: str, expected: str | None) -> None:
    text = text.replace("F", _FENCE)
    expected = text if expected is None else expected.replace("F", _FENCE)

    assert escape_plain_text(text) == expected
    assert _headings(f"{expected}\n\n## last") == ["last"]


@pytest.mark.parametrize("mode", _MODES)
def test_signature_is_stripped_or_escaped(tmp_path: Path, mode: str) -> None:
    msg = _message(f"Hi\n{_FENCE}\n--\n{_FENCE}\nThanks\n-- \nBob")

    assert _markdown(tmp_path, msg, thread_mode=mode, strip_signatures=False) == (
        f"Hi\n{_FENCE}\n--\n{_FENCE}\nThanks\n\\-- \nBob"
    )
    assert _markdown(tmp_path, msg, thread_mode=mode, strip_signatures=True) == (
        f"Hi\n{_FENCE}\n--\n{_FENCE}\nThanks"
    )


@pytest.mark.parametrize("quoted", [False, True])
def test_no_short_plain_text_yields_a_heading(quoted: bool) -> None:
    kinds = ["text", "", "---", "-- ", "-", "===", "   ---", "    ---", "## H", "#", _FENCE, "~~~"]
    more = [
        *kinds, "\uff12. b", "\u0661) b", "~~~\u00a0", _FENCE + "\u3000", "~~~\x1f", "---\u00a0", "===\u3000",
        "- " + _FENCE, "  1. a", "   - a",
    ]
    for size, used in [(1, more), (2, more), (3, more), (4, kinds)]:
        for lines in itertools.product(used, repeat=size):
            content = "\n".join(lines)
            if not content.strip():
                continue
            body = _inline_quote(content) if quoted else _rendered(content)
            assert _headings(body) == [], f"{content!r}\n{body}"
            assert _headings(f"{body}\n\n## last") == ["last"], f"{content!r}\n{body}"


# Inline quotes --------------------------------------------------------------


def _rendered(content: str) -> str:
    zone = Zone(kind=ZoneKind.BODY, content=content, source_kind="plain")
    return render_markdown(_PARSED, ThreadedContent(zones=[zone])).body


def _inline_quote(content: str, source_kind: str = "plain") -> str:
    zone = Zone(
        kind=ZoneKind.QUOTED, content=content, source_kind=source_kind, metadata={"inline_quote": "true"}
    )
    return render_markdown(_PARSED, ThreadedContent(zones=[zone])).body


def test_inline_quote_escapes_after_its_markers() -> None:
    content = f"# a\n> ## b\n> {_FENCE}\n> # code\n> {_FENCE}\n{_FENCE}\n> # c\n{_FENCE}\n#tag"

    assert _inline_quote(content) == (
        f"> \\# a\n> > \\## b\n> > {_FENCE}\n> > # code\n> > {_FENCE}\n"
        # A change of quote depth ends a fence for a Markdown reader.
        f"> \\{_FENCE}\n> > \\# c\n> \\{_FENCE}\n> #tag"
    )


def test_inline_quote_text_goes_on_across_quote_depths() -> None:
    # Without a blank line, "x" continues the deeper quote's paragraph, and
    # the list item in it stays open.
    assert _inline_quote("> a\nx\n> ---") == "> > a\n> x\n> > \\---"
    assert _headings("> > a\n> x\n> > ---") == ["a\nx"]
    text = f"> - a\nx\n>   {_FENCE}\n> y\n> # H\n> {_FENCE}"
    assert _headings("\n".join(f"> {line}" for line in text.split("\n"))) == ["H"]
    assert _headings(_inline_quote(text)) == []
    # A deeper quote or a blank line ends the text.
    assert _inline_quote("a\n> ---") == "> a\n> > ---"
    assert _inline_quote("> a\n\n> ---") == "> > a\n>\n> > ---"


def test_inline_quote_tab_width_depends_on_the_column() -> None:
    # After "> " a tab is two columns wide, so the line is still a heading.
    assert _inline_quote("a\n\t# b") == "> a\n>   \\# b"
    assert _headings("> a\n> \t# b") == ["b"]
    # After "> > " it is four columns wide, as at the margin.
    assert _inline_quote("> a\n> \t# b") == "> > a\n> >     # b"
    assert _headings("> > a\n> >     # b") == []
    # Code keeps its tabs; only the fence lines are written with spaces.
    assert _inline_quote(f">> \t{_FENCE}\n>> \t# c\n>> {_FENCE}") == (
        f"> > >   {_FENCE}\n> > > \t# c\n> > > {_FENCE}"
    )


def test_inline_quote_carriage_return_stays_in_the_quote() -> None:
    assert _inline_quote("a\r# b\r\nc") == "> a\n> \\# b\n> c"


def test_html_zones_are_not_escaped_again() -> None:
    content = "\\# a\n\n# real\n\n" + _FENCE
    assert _inline_quote(content, "html") == f"> \\# a\n>\n> # real\n>\n> {_FENCE}"
    zone = Zone(kind=ZoneKind.BODY, content=content, source_kind="html")
    assert render_markdown(_PARSED, ThreadedContent(zones=[zone])).body == content


# Every way a plain-text zone reaches the output -----------------------------

_ESCAPED = "\\" + _FORGED
_HOSTILE = f"{_FORGED}\n\n{_FENCE}\n# code\n{_FENCE}\n\n{_FENCE}\n{_FORGED}"
_SAFE = f"{_ESCAPED}\n\n{_FENCE}\n# code\n{_FENCE}\n\n\\{_FENCE}\n{_ESCAPED}"
_FORWARD = "---------- Forwarded message ---------\nFrom: Bob <bob@example.com>\nSubject: Old\n\n"
_WROTE = "On Mon, Mar 2, 2026 at 9:00 AM Carol <carol@example.com> wrote:"
_QUOTED = "\n".join(f"> {line}".rstrip() for line in _HOSTILE.split("\n"))


@pytest.mark.parametrize("wrapped", [False, True], ids=["plain", "pre"])
@pytest.mark.parametrize(
    ("body", "mode", "expected", "headings"),
    [
        (f"Hi\n\n{_HOSTILE}", "latest", f"Hi\n\n{_SAFE}", []),
        (f"Hi\n\n{_HOSTILE}", "structured", f"Hi\n\n{_SAFE}", []),
        (
            f"Hi\n\n{_FORWARD}{_HOSTILE}", "structured",
            f"Hi\n\n## Forwarded from Bob <bob@example.com> \u2014 Old\n\n{_SAFE}",
            ["Forwarded from Bob <bob@example.com> \u2014 Old"],
        ),
        (
            f"Hi\n\n{_WROTE}\n{_QUOTED}", "structured",
            f"Hi\n\n## From Carol <carol@example.com> (Mon, Mar 2, 2026 at 9:00 AM)\n\n{_SAFE}",
            ["From Carol <carol@example.com> (Mon, Mar 2, 2026 at 9:00 AM)"],
        ),
    ],
    ids=["body-latest", "body-structured", "forward-section", "reply-section"],
)
def test_sections_escape_the_sender_text_once(
    tmp_path: Path, body: str, mode: str, expected: str, headings: list[str], wrapped: bool
) -> None:
    msg = _message(f"<pre>{html.escape(body)}</pre>", subtype="html") if wrapped else _message(body)

    markdown = _markdown(tmp_path, msg, thread_mode=mode)

    assert markdown == expected
    assert _headings(markdown) == headings


@pytest.mark.parametrize("mode", _MODES)
def test_forward_in_latest_mode_and_quote_only_fallback(tmp_path: Path, mode: str) -> None:
    if mode == "latest":
        forwarded = _markdown(tmp_path, _message(f"Hi\n\n{_FORWARD}{_HOSTILE}"), thread_mode=mode)
        assert forwarded.endswith(f"Subject: Old\n\n{_SAFE}")
        assert _headings(forwarded) == []

    # Only history, unquoted (Outlook): both modes render it as the body.
    outlook = "-----Original Message-----\nFrom: Bob\nSent: Monday, March 2, 2026 9:00 AM\nTo: A\nSubject: Old\n\n"
    quote_only = _markdown(tmp_path, _message(outlook + _HOSTILE), thread_mode=mode)
    assert quote_only.endswith(f"Subject: Old\n\n{_SAFE}")
    assert _headings(quote_only) == []

    # A quoted line starts with an escaped ">", so it needs no second escape.
    quoted = _markdown(tmp_path, _message(f"{_WROTE}\n{_QUOTED}"), thread_mode=mode)
    assert f"&gt; {_FORGED}\n" in quoted
    assert _headings(quoted) == []


@pytest.mark.parametrize("mode", _MODES)
def test_attached_messages_and_reports_keep_their_headings(tmp_path: Path, mode: str) -> None:
    innermost = _message(_HOSTILE)
    middle = _message(f"Middle\n\n{_HOSTILE}", attached=innermost)
    msg = _message(f"Outer\n\n{_HOSTILE}", attached=middle)
    report = EmailMessage()
    report["Content-Type"] = "message/delivery-status"
    fields = EmailMessage()
    fields["Final-Recipient"] = "rfc822; # x"
    fields["Status"] = "5.1.1"
    report.set_payload([fields])
    msg.attach(report)

    markdown = _markdown(tmp_path, msg, thread_mode=mode)

    attached = "## Attached message from alice@example.com \u2014 query"
    assert markdown == (
        f"Outer\n\n{_SAFE}\n\n{attached}\n\nMiddle\n\n{_SAFE}\n\n{attached}\n\n{_SAFE}"
        f"\n\n## Delivery report\n\n{_FENCE}text\nFinal-Recipient: rfc822; # x\nStatus: 5.1.1\n{_FENCE}"
    )
    assert _headings(markdown) == [attached[3:], attached[3:], "Delivery report"]
