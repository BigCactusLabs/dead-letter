"""Fenced code protection for the history splitting of HTML-derived Markdown."""

from __future__ import annotations

import random
from pathlib import Path

import pytest
from markdown_it import MarkdownIt

from dead_letter.core import _pipeline, html_to_markdown_adapter
from dead_letter.core import convert
from dead_letter.core.attribution import _strip_leading_quote_markers, parse_attribution_line
from dead_letter.core.code_fences import CodeFenceVault, _CodeFenceTracker
from dead_letter.core.forwarding import parse_forward_headers, split_forward_marker
from dead_letter.core.html import html_to_markdown
from dead_letter.core.text_conversation import parse_email_replies, segment_text_conversation
from dead_letter.core.types import ConversationZone, ConvertOptions, ThreadMode, ThreadOrder, ZoneKind
from dead_letter.core.zone_cleanup import cleanup_zones

_PARSER = MarkdownIt("commonmark")
_F = "\x60" * 3


def _extents(vault: CodeFenceVault, original: str, protected: str) -> set[int]:
    """Original line numbers hidden behind placeholders."""
    hidden: set[int] = set()
    line_number = 0
    for line in protected.split("\n"):
        if vault.marker in line:
            index = int(line.split(vault.marker)[1])
            size = vault._blocks[index].source.count("\n") + 1
            hidden.update(range(line_number, line_number + size))
            line_number += size
        else:
            line_number += 1
    assert line_number == original.count("\n") + 1
    return hidden


def _protect(vault: CodeFenceVault, text: str) -> str:
    protected = vault.protect(text)
    assert protected is not None
    return protected


def _restore(vault: CodeFenceVault, text: str) -> str:
    restored = vault.restore(text)
    assert restored is not None
    return restored


def _code_lines(markdown: str, kinds: set[str]) -> set[int]:
    lines: set[int] = set()
    for token in _PARSER.parse(markdown):
        if token.type in kinds and token.map is not None:
            lines.update(range(*token.map))
    return lines


def _assert_covers(markdown: str, kinds: set[str]) -> bool:
    """Every line the parser reads as code is hidden, unless protect declined."""
    vault = CodeFenceVault.for_texts([markdown])
    assert vault is not None
    protected = vault.protect(markdown)
    if protected is None:
        return False
    missing = _code_lines(markdown, kinds) - _extents(vault, markdown, protected)
    assert not missing, (markdown, sorted(missing))
    assert vault.restore(protected) is not None
    return True


@pytest.mark.parametrize(
    "markdown",
    [
        # Checklist shapes: tilde, indented, quoted and list fences, a longer
        # fence holding a shorter one, a tilde info string with a backtick.
        "~~~\n<b>\n~~~",
        f"   {_F}\n<b>\n   {_F}",
        f"> {_F}\n> <b>\n> {_F}",
        f"- item\n\n  {_F}\n  <b>\n  {_F}\n- next",
        f"{_F}\x60\n{_F}\n<b>\n{_F}\n{_F}\x60",
        "~~~ a\x60b\n<b>\n~~~",
        # Not fences: a code span, a backtick info string, indented four or
        # with a tab (the protector may still hide these lines).
        f"{_F} aa {_F}\n<b>",
        f"{_F}a\x60b\n<b>",
        f"    {_F}\n<b>\n    {_F}",
        f"\t{_F}\n<b>",
        # An open fence ends with its quote; a later fence opens a new block.
        f"> {_F}\n> a\n\nX\n{_F}\n<b>\n",
        # Closers that do not close.
        f"{_F}\x60\n<b>\n{_F}\n~~~~\n    {_F}\x60\n{_F}\x60 x\n<b>\n{_F}\x60",
        # Line and space characters CommonMark does not treat as such.
        f"{_F}\na\u2028{_F}\n{_F}\x0c\n {_F}\n{_F} \nb\x85c\x0bd\x1ce\x1df\x1eg\u2029\n<b>\n{_F}",
        f" {_F}\n<b>\n　{_F}\n<i>",
        f"{_F}\na\x00b\n<b>\n{_F}\n<i>",
    ],
)
def test_protected_extent_covers_every_parsed_fence(markdown: str) -> None:
    _assert_covers(markdown, {"fence", "code_block"} if "    " not in markdown and "\t" not in markdown else {"fence"})


def test_container_end_closes_the_hidden_extent_exactly() -> None:
    vault = CodeFenceVault("\U000f0000")
    protected = vault.protect(f"> {_F}\n> a\n\nX\n{_F}\n<b>\n")

    assert protected == "> \U000f00000\U000f0000\n\nX\n\U000f00001\U000f0000"
    assert vault.restore(protected) == f"> {_F}\n> a\n> {_F}\n\nX\n{_F}\n<b>\n\n{_F}"


_SOUP_PREFIXES = ["", " ", "  ", "   ", "    ", "\t", "> ", ">", "> > ", ">  ", "- ", "1. ", "  > ", "-   ", "* > "]
_SOUP_BODIES = [
    _F, _F + "\x60", "~~~", "~~~~", _F + " x", _F + "a\x60b", "text", "", "<b>",
    _F + "\x0c", " " + _F, "a\u2028" + _F, "\x00" + _F, "- item", "> quote",
]


def test_protected_extent_covers_fences_in_generated_markdown() -> None:
    # Indented code blocks are left out: the converter writes none of its
    # own (see the converter-output test below), so arbitrary indentation
    # here only stands for text.
    rng = random.Random(20261215)
    protected = 0
    for _ in range(3000):
        lines = [rng.choice(_SOUP_PREFIXES) + rng.choice(_SOUP_BODIES) for _ in range(rng.randint(1, 12))]
        protected += _assert_covers("\n".join(lines), {"fence"})
    assert protected > 600


def _random_html(rng: random.Random, depth: int = 0) -> str:
    code_lines = [_F, "~~~", "> q", "-- ", "<b>", "From: a", "  - x", "", "    four", "\tTab", _F + "\x60"]
    parts = []
    for _ in range(rng.randint(1, 4)):
        choice = rng.randrange(6 if depth < 3 else 2)
        if choice == 0:
            parts.append("<p>text &lt;b&gt;</p>")
        elif choice == 1:
            text = "\n".join(rng.choice(code_lines) for _ in range(rng.randint(1, 5)))
            parts.append("<pre>" + text.replace("&", "&amp;").replace("<", "&lt;") + "</pre>")
        elif choice == 2:
            parts.append("<blockquote>" + _random_html(rng, depth + 1) + "</blockquote>")
        elif choice == 3:
            tag = rng.choice(["ul", "ol"])
            items = "".join("<li>item" + _random_html(rng, depth + 1) + "</li>" for _ in range(rng.randint(1, 2)))
            parts.append(f"<{tag}>{items}</{tag}>")
        elif choice == 4:
            parts.append("<p>a<br>b <code>x\ny</code></p>")
        else:
            parts.append("<table><tr><td><pre>a\nb</pre></td></tr></table>")
    return "".join(parts)


def test_protected_extent_covers_all_code_in_converter_output() -> None:
    rng = random.Random(15)
    protected = 0
    for _ in range(400):
        markdown = html_to_markdown(_random_html(rng)).markdown
        assert _code_lines(markdown, {"code_block"}) == set(), markdown
        protected += _assert_covers(markdown, {"fence", "code_block"})
    assert protected == 400


def test_marker_is_absent_from_every_text() -> None:
    texts = ["\U000f0000\U000f0001", "\U000f0002 and \U000f00000\U000f0000"]
    vault = CodeFenceVault.for_texts(texts)

    assert vault is not None and vault.marker == "\U000f0003"
    crowded = CodeFenceVault.for_texts(["".join(chr(c) for c in range(0xF0000, 0xFFFFE)) + "\U00100000"])
    assert crowded is not None and crowded.marker == "\U00100001"


def test_restore_is_literal_and_single_pass() -> None:
    code = f"{_F}\n\\1 \\g<0> \\' \\& \U000f00010\U000f0001\n{_F}"
    vault = CodeFenceVault.for_texts([code])
    assert vault is not None and vault.marker == "\U000f0000"
    protected = _protect(vault, f"a\n{code}\nb")

    assert vault.restore(protected) == f"a\n{code}\nb"


@pytest.mark.parametrize(
    "mangle",
    [
        lambda line: "# " + line,
        lambda line: "text " + line,
        lambda line: line + " text",
        lambda line: line[:-1],
        lambda line: line[1:],
        lambda line: line.replace("0", "7"),
        lambda line: line.replace("0", "0" * 30),
    ],
)
def test_altered_placeholder_fails_closed(mangle) -> None:
    vault = CodeFenceVault("\U000f0000")
    protected = _protect(vault, f"a\n{_F}\n<b>\n{_F}")
    head, line = protected.split("\n")

    assert vault.restore(f"{head}\n{mangle(line)}") is None


def test_repeated_or_leftover_placeholder_fails_closed() -> None:
    vault = CodeFenceVault("\U000f0000")
    line = _protect(vault, f"{_F}\n<b>\n{_F}")
    zone = ConversationZone(kind=ZoneKind.BODY, content=line, source_kind="html")

    assert vault.restore_zones([zone]) is not None
    assert vault.restore_zones([zone, zone]) is None
    assert vault.restore_zones([zone, ConversationZone(kind=ZoneKind.BODY, content="\U000f0000", source_kind="html")]) is None
    leftover = ConversationZone(kind=ZoneKind.QUOTED, content="x", source_kind="html", metadata={"k": "\U000f0000"})
    assert vault.restore_zones([leftover]) is None


def test_metadata_keeps_blocks_only_in_the_quoted_snapshot() -> None:
    vault = CodeFenceVault("\U000f0000")
    line = _protect(vault, f"> {_F}\n> <b>\n> {_F}")
    zone = ConversationZone(
        kind=ZoneKind.QUOTED,
        content=line.removeprefix("> "),
        source_kind="html",
        metadata={"_quoted_original": f"On x wrote:\n{line}", "attribution_from": f"Bob {line}", "attribution_date": line},
    )

    zones = vault.restore_zones([zone])
    assert zones is not None
    [restored] = zones
    assert restored.content == f"{_F}\n<b>\n{_F}"
    assert restored.metadata == {"_quoted_original": f"On x wrote:\n> {_F}\n> <b>\n> {_F}", "attribution_from": "Bob >", "attribution_date": ">"}


@pytest.mark.parametrize("new_prefix", ["", "> ", "> > > ", "  ", "- "])
def test_restored_block_takes_the_placeholder_line_prefix(new_prefix: str) -> None:
    original = f"> > {_F}\n> > <b>\n> >\n> >   indented\n> > {_F}"
    vault = CodeFenceVault("\U000f0000")
    line = _protect(vault, original)
    restored = _restore(vault, new_prefix + line.removeprefix("> > "))

    [fence] = [token for token in _PARSER.parse(restored) if token.type == "fence"]
    assert fence.content == "<b>\n\n  indented\n"
    assert fence.level == new_prefix.count(">") + (2 if "-" in new_prefix else 0)


def test_placeholder_line_passes_every_text_pass_unchanged() -> None:
    vault = CodeFenceVault("\U000f0000")
    line = _protect(vault, f"{_F}\n-- \n{_F}")
    assert not set(line) & set(" >-_#")
    for text in (line, f"> {line}", f"  {line}"):
        assert [str(reply.content) for reply in parse_email_replies(text)] == [text]
        result = segment_text_conversation(text, split_forwards=True)
        assert [zone.content.strip() for zone in result.zones] == [text.strip()]
        assert split_forward_marker(text) == (None, text)
        assert parse_attribution_line(text) is None
        assert parse_forward_headers(text) is None
        assert _pipeline._split_outlook_blocks(text) == []
        assert _strip_leading_quote_markers(text) == text.removeprefix("> ")
        options = ConvertOptions(strip_signatures=True, strip_disclaimers=True, strip_quoted_headers=True)
        zones = [ConversationZone(kind=kind, content=text, source_kind="html") for kind in ZoneKind]
        assert [zone.content.strip() for zone in cleanup_zones(zones, options)] == [text.strip()] * len(ZoneKind)
    history = f"Hi\n\n{line}\n\n-----Original Message-----\nFrom: Bob\nSent: Monday, March 2, 2026 9:00 AM\nTo: A\n\nOld"
    zones = segment_text_conversation(history).zones
    assert [zone.kind for zone in zones] == [ZoneKind.BODY, ZoneKind.QUOTED]
    assert zones[0].content == f"Hi\n\n{line}"


def test_marker_exhaustion_emits_the_body_without_splitting(tmp_path: Path) -> None:
    from email.message import EmailMessage

    every = "".join(chr(c) for start, stop in ((0xF0000, 0xFFFFE), (0x100000, 0x10FFFE), (0xE002, 0xF900)) for c in range(start, stop))
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "bob@example.com"
    msg["Subject"] = "Test"
    msg.set_content(
        "<p>Reply.</p><p>-----Original Message-----<br>From: Carol<br>Sent: Sunday, March 1, 2026 8:00 AM"
        f"<br>To: Alice<br>Subject: Older</p><p>{every}</p><pre>&lt;img src=x onerror=alert(1)&gt;</pre>",
        subtype="html",
    )
    eml = tmp_path / "message.eml"
    eml.write_bytes(bytes(msg))
    result = convert(eml, output=tmp_path / "message.md", options=ConvertOptions(thread_mode=ThreadMode.STRUCTURED))
    body = (tmp_path / "message.md").read_text(encoding="utf-8").split("\n---\n", 1)[1]

    assert result.success
    assert "## From" not in body
    assert f"{_F}\n<img src=x onerror=alert(1)>\n{_F}" in body


def test_plain_text_bodies_are_never_protected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from email.message import EmailMessage

    calls: list[str] = []
    monkeypatch.setattr(CodeFenceVault, "protect", lambda self, text: calls.append(text))
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "bob@example.com"
    msg["Subject"] = "Test"
    msg.set_content(
        f"Reply.\n\n{_F}\ncode\n-----Original Message-----\nFrom: Carol\nSent: Sunday, March 1, 2026 8:00 AM\n"
        f"To: Alice\nSubject: Older\n\n<b>\n{_F}\n"
    )
    eml = tmp_path / "message.eml"
    eml.write_bytes(bytes(msg))
    for mode in ThreadMode:
        for order in ThreadOrder:
            options = ConvertOptions(thread_mode=mode, thread_order=order)
            assert convert(eml, output=tmp_path / f"{mode}-{order}.md", options=options).success

    assert calls == []



# The line tracker behind the converter's own passes follows the same rule:
# every line the reference parser reads as fenced code is a code line to it.
def _tracker_lines(markdown: str) -> set[int]:
    tracker = _CodeFenceTracker()
    return {number for number, line in enumerate(markdown.split("\n")) if tracker.in_code(line)}


def _tracker_inputs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every text the adapter's tracker-using passes read."""
    seen: list[str] = []
    for name in ("_normalize_list_indentation", "_join_wrapped_header_lines"):
        original = getattr(html_to_markdown_adapter, name)

        def recording(markdown: str, original=original) -> str:
            seen.append(markdown)
            return original(markdown)

        monkeypatch.setattr(html_to_markdown_adapter, name, recording)
    return seen


def _list_nested_pre(levels: int, tag: str, quote: bool, items_before: int) -> str:
    html = f"<pre>code line\n{_F}\n~~~\n  - y\n&gt; q\n**From:** a\nb</pre>"
    for level in range(levels):
        before = "".join(f"<li>before{level}</li>" for _ in range(items_before))
        html = f"<{tag}>{before}<li>item{level}{html}</li><li>next{level}</li></{tag}>"
    if quote:
        html = f"<blockquote>{html}</blockquote>"
    return html + "<p><b>From:</b> Alice\nAnderson</p>"


@pytest.mark.parametrize("levels", [1, 2, 3, 4])
@pytest.mark.parametrize("tag", ["ul", "ol"])
@pytest.mark.parametrize("quote", [False, True])
@pytest.mark.parametrize("items_before", [0, 9])
def test_tracker_follows_a_pre_nested_in_lists_like_the_reference_parser(
    monkeypatch: pytest.MonkeyPatch, levels: int, tag: str, quote: bool, items_before: int
) -> None:
    seen = _tracker_inputs(monkeypatch)

    html_to_markdown_adapter.convert_html_to_markdown(_list_nested_pre(levels, tag, quote, items_before))

    assert len(seen) == 2
    for markdown in seen:
        parsed = _code_lines(markdown, {"fence", "code_block"})
        assert len(parsed) == 9, markdown
        # Equal, not only covering: the passes resume after the block.
        assert _tracker_lines(markdown) == parsed, markdown


def test_tracker_covers_all_code_in_converter_output(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _tracker_inputs(monkeypatch)
    rng = random.Random(1216)
    for _ in range(400):
        html_to_markdown_adapter.convert_html_to_markdown(_random_html(rng))
    assert len(seen) == 800
    for markdown in seen:
        missing = _code_lines(markdown, {"fence", "code_block"}) - _tracker_lines(markdown)
        assert not missing, (markdown, sorted(missing))


def test_tracker_covers_fences_in_generated_markdown() -> None:
    # As for the vault, indented code blocks are left out: the converter
    # writes none, so indentation here only stands for list containers.
    rng = random.Random(20261216)
    prefixes = [*_SOUP_PREFIXES, "      ", "  - ", ">     ", "10. ", ">- ", "- >", "    - "]
    bodies = [*_SOUP_BODIES, "  " + _F, "   " + _F, "    " + _F, "\t" + _F]
    for _ in range(4000):
        markdown = "\n".join(rng.choice(prefixes) + rng.choice(bodies) for _ in range(rng.randint(1, 12)))
        missing = _code_lines(markdown, {"fence"}) - _tracker_lines(markdown)
        assert not missing, (markdown, sorted(missing))


@pytest.mark.parametrize(
    ("markdown", "code"),
    [
        # The fence column, not the container prefix, decides the closer.
        (f"- a\n  - b\n\n    {_F}\n    x\n    {_F}\n\n**From:** A", {3, 4, 5}),
        (f"> - a\n>   - b\n>\n>     {_F}\n>     x\n>     {_F}\n\nafter", {3, 4, 5}),
        # A closer indented past the opener's column within the container's slack.
        (f"{_F}\nx\n   {_F}\nafter", {0, 1, 2}),
        (f"- {_F}\n  x\n     {_F}\nafter", {0, 1, 2}),
        # Doubtful closers and lines that may leave the container: code to the end.
        (f"    {_F}\n    x\n     {_F}\nafter", {0, 1, 2, 3}),
        (f"- {_F}\n{_F}\n1. step\n  - detail", {0, 1, 2, 3}),
        (f"\t{_F}\nafter", {0, 1}),
        # A quote marker may take one of a closer's spaces as its optional space.
        (f">{_F}\n>    {_F}\n> {_F}\n> x\n> {_F}\nafter", {0, 1, 2, 3, 4, 5}),
        (f">- {_F}\n>    {_F}\n>  x\nafter", {0, 1, 2, 3}),
        # Fewer quote markers end the quote and the block with it.
        (f"> {_F}\n> x\nafter\n{_F}\ny\n{_F}\nz", {0, 1, 3, 4, 5}),
    ],
)
def test_tracker_closes_at_the_opener_column(markdown: str, code: set[int]) -> None:
    assert _tracker_lines(markdown) == code
    assert _code_lines(markdown, {"fence"}) <= code


def test_tracker_reads_a_fence_indented_four_columns_outside_a_list_as_a_fence() -> None:
    # The tracker does not see list items, so it reads a fence run four or
    # more columns in as a fence opened at that column: lines indented as far
    # stay inside, a fence at that column closes it, and a less indented line
    # (which may leave a list item) keeps every later line inside. Without an
    # enclosing list item the reference parser reads such a line as an
    # indented code block, which the converter never writes.
    closed = f"    {_F}\n    a\n    {_F}\nb\n{_F}\nc\n{_F}\nd"
    unclosed = f"    {_F}\nb\nc"

    assert _tracker_lines(closed) == {0, 1, 2, 4, 5, 6}
    assert _code_lines(closed, {"code_block"}) == {0, 1, 2}
    assert _tracker_lines(unclosed) == {0, 1, 2}
    assert _code_lines(unclosed, {"code_block"}) == {0}
