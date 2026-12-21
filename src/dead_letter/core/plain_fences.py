"""Fenced code blocks and headings in plain-text zones.

A plain-text body is not authored as Markdown, but the output is read as
Markdown. Code the sender fenced stays readable, while a line that would forge
a heading, or a fence that would never close, is escaped.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from dataclasses import dataclass, field, replace
from itertools import groupby

from dead_letter.core.code_fences import _FENCE_LIKE_RE, _LINE_END_RE, may_contain_fence

_INDENT_RE = re.compile(r"[ \t]*")
_FENCE_RUN_RE = re.compile(r"(?P<fence>`{3,}+|~{3,}+)(?P<info>.*)", re.DOTALL)
_ATX_HEADING_RE = re.compile(r"#{1,6}(?:[ \t]|\Z)")
_LIST_ITEM_RE = re.compile(r"[ \t]*(?:[-+*]|[0-9]{1,9}[.)])(?:[ \t]|\Z)")
_UNDERLINE_RE = re.compile(r"(?:=+|-+)[ \t]*\Z")
_THEMATIC_BREAK_RE = re.compile(r"([-*_])(?:[ \t]*\1){2,}[ \t]*\Z")
_EMPTY_ITEM_RE = re.compile(r"(?:[-+*]|[0-9]{1,9}[.)])[ \t]*\Z")
# A list item that starts with a word. Only a bullet or the number 1 can start
# a list directly below paragraph text.
_ITEM_WORD_RE = re.compile(r"(?:(?P<interrupts>[-+*]|1[.)])|[0-9]{1,9}[.)])[ ]{1,4}(?![0-9]{1,9}[.)]|_)\w")
_WORD_RE = re.compile(r"\w")
# The least indentation that can continue a list item: a one-character marker
# and one space. A line further left ends every list item, unless it goes on
# with the text of one.
_LIST_CONTENT_INDENT = 2


@dataclass(slots=True)
class _Fences:
    """Line indexes of the paired fences and of the openers that are not one."""

    paired: list[tuple[int, int]] = field(default_factory=list)
    unpaired: list[int] = field(default_factory=list)


class _Closers:
    """The nearest following fence closer of one character, for lines read last to first."""

    __slots__ = ("_stack",)

    def __init__(self) -> None:
        # (-run, line): the nearest closer last, longer runs before it. A
        # closer behind a nearer one at least as long is never the answer.
        self._stack: list[tuple[int, int]] = []

    def add(self, run: int, line: int) -> None:
        while self._stack and -self._stack[-1][0] <= run:
            self._stack.pop()
        self._stack.append((-run, line))

    def nearest(self, run: int) -> int | None:
        found = bisect_right(self._stack, -run, key=lambda closer: closer[0])
        return self._stack[found - 1][1] if found else None


def _indent(line: str, column: int) -> tuple[int, str]:
    """Width of the indentation of *line*, which starts at *column*, and the rest."""
    end = _INDENT_RE.match(line).end()  # type: ignore[union-attr]
    at = column
    for char in line[:end]:
        at += 4 - at % 4 if char == "\t" else 1
    return at - column, line[end:]


def _spaced(line: str, column: int) -> str:
    """*line* with its indentation written as spaces of the same width."""
    width, rest = _indent(line, column)
    return " " * width + rest


@dataclass(slots=True)
class _Lists:
    """Whether a list item, and a fence inside it, may be open for a Markdown reader."""

    item: bool = False
    # An open fence that the scan does not count, such as one behind a list
    # marker or indented by four or more columns.
    fence: bool = False
    blank: bool = False

    def read(self, indent: int, rest: str) -> None:
        if not rest:
            self.blank = True
            return
        starts_item = _LIST_ITEM_RE.match(rest) is not None
        if indent < _LIST_CONTENT_INDENT:
            self.fence = False
            # Below a blank line there is no text to go on with.
            if self.blank and not starts_item:
                self.item = False
        self.item = self.item or starts_item
        self.blank = False


def _scan(lines: list[str], column: int, lists: _Lists) -> _Fences:
    """Find the CommonMark fences in *lines*, in time linear in their length.

    A fence counts only when it is closed. After a list item, a fence indented
    far enough to sit inside the item ends early for a Markdown reader when a
    line leaves the item, and what is code then depends on the list. Such a
    fence counts only when every line keeps the opener's indentation and no
    other fence can be open or close it; otherwise its opener is unpaired.
    *lists* is the state before *lines*, and is left as it is.
    """
    fences = _Fences()
    if not any(may_contain_fence(line) for line in lines):
        return fences

    split = [_indent(line, column) for line in lines]
    # For each opener, read backwards: its closer, and whether the fence stays
    # inside a list item that may hold it.
    closers = {"`": _Closers(), "~": _Closers()}
    any_indent = {"`": _Closers(), "~": _Closers()}
    leaves = [len(lines)] * 4
    openers: dict[int, tuple[int | None, bool]] = {}
    for index in range(len(lines) - 1, -1, -1):
        indent, rest = split[index]
        run = _FENCE_RUN_RE.match(rest)
        if run is not None:
            char, length = run["fence"][0], len(run["fence"])
            if indent <= 3 and not (char == "`" and "`" in run["info"]):
                closer = closers[char].nearest(length)
                contained = (
                    closer is not None
                    and closer < leaves[indent]
                    and closer == any_indent[char].nearest(length)
                )
                openers[index] = (closer, contained)
            if not run["info"].strip(" \t"):
                any_indent[char].add(length, index)
                if indent <= 3:
                    closers[char].add(length, index)
        if rest:
            for width in range(indent + 1, len(leaves)):
                leaves[width] = index

    lists = replace(lists)
    index = 0
    while index < len(lines):
        indent, rest = split[index]
        lists.read(indent, rest)
        if index in openers:
            closer, contained = openers[index]
            in_item = lists.item and indent >= _LIST_CONTENT_INDENT
            if closer is not None and (not in_item or (contained and not lists.fence)):
                fences.paired.append((index, closer))
                index = closer + 1
                continue
            fences.unpaired.append(index)
        elif lists.item and _FENCE_LIKE_RE.match(lines[index]) is not None:
            lists.fence = True
        index += 1
    return fences


class _Paragraph:
    """Whether the lines read so far end in paragraph text.

    ``text`` also covers every doubtful case, so an underline is never missed;
    ``item`` is text that surely belongs to a list item, which a line at the
    margin cannot underline.
    """

    __slots__ = ("_column", "_open", "_state", "lists")

    def __init__(self) -> None:
        self.lists = _Lists()
        self._column = 0
        self._state = ""
        # Quote depths, deepest last, whose text a later line may continue.
        self._open: list[int] = []

    def enter(self, depth: int, column: int) -> None:
        """Start a run of lines at another quote depth.

        A deeper quote ends the text around it. A shallower line can continue
        the text of a deeper quote, which then goes on at its own depth.
        """
        self._column = column
        self.lists.fence = False
        while self._open and self._open[0] < depth:
            self._open.pop(0)
        self._state = "text" if self._open and self._open[0] == depth else ""

    def leave(self, depth: int) -> None:
        if self._state and depth not in self._open:
            self._open.insert(0, depth)

    def end(self) -> None:
        self._state = ""
        self._open.clear()

    def underlined_by(self, indent: int, rest: str) -> bool:
        """Whether this next line would make the text a setext heading."""
        if not self._state or _UNDERLINE_RE.match(rest) is None:
            return False
        if indent > 3 and not self.lists.item:
            return False  # A list item can hold text, and its underline, this far in.
        return self._state == "text" or indent >= _LIST_CONTENT_INDENT

    def add(self, line: str, indent: int, rest: str, *, fence: bool) -> None:
        """Read a line that is not in a counted fence; *fence* says it looks like one."""
        self.lists.read(indent, rest)
        if fence and self.lists.item:
            self.lists.fence = True
        if not rest or (indent <= 3 and _THEMATIC_BREAK_RE.match(rest)):
            self.end()
        elif _LIST_ITEM_RE.match(rest):
            # Inside an open fence a list-like line is code, not an item.
            word = _ITEM_WORD_RE.match(rest) if indent <= 3 and not self.lists.fence else None
            if word is not None and (not self._state or word["interrupts"]):
                self._state = "item"
            elif self._state or indent > 3 or _EMPTY_ITEM_RE.match(rest) is None:
                self._state = "text"
        elif self._state == "item" and _WORD_RE.match(rest):
            pass
        elif (
            not self._state and indent > 3 and not self.lists.item
            and not (self._column and "\t" in line[:len(line) - len(rest)])
        ):
            pass  # Indented code.
        else:
            self._state = "text"


def fenced_spans(text: str) -> list[tuple[int, int]]:
    """Offsets of each paired fence in *text*, closing line included."""
    if not may_contain_fence(text):
        return []
    # Zones are stripped before they are rendered, which can move an indented
    # first line to the margin.
    start = len(text) - len(text.lstrip())
    parts = _LINE_END_RE.split(text[start:])
    starts: list[int] = []
    offset = start
    for index, part in enumerate(parts):
        if index % 2 == 0:
            starts.append(offset)
        offset += len(part)
    lines = parts[0::2]
    return [(starts[first], starts[last] + len(lines[last])) for first, last in _scan(lines, 0, _Lists()).paired]


def _escape_lines(lines: list[str], column: int, paragraph: _Paragraph) -> list[str]:
    """Escape each heading outside a paired fence, and each unpaired opener.

    An ATX heading is escaped before its first ``#``, a setext heading before
    its underline; an underline character run below no paragraph text is kept.
    *column* is where the lines start in the output, after any quote markers;
    a tab is as wide as it takes to reach the next multiple of four. Markdown
    readers disagree on that width after nested quote markers, so there the
    indentation of a fence, heading or underline is written as spaces.
    """
    if column:
        lines = [_spaced(line, column) if _FENCE_LIKE_RE.match(line) else line for line in lines]
    fences = _scan(lines, column, paragraph.lists)
    unpaired = set(fences.unpaired)
    openers = {first for first, _last in fences.paired}
    code = {index for first, last in fences.paired for index in range(first, last + 1)}
    escaped: list[str] = []
    for index, line in enumerate(lines):
        if index in code:
            if index in openers:
                paragraph.lists.read(*_indent(line, column))
            paragraph.end()
        else:
            indent, rest = _indent(line, column)
            fence = _FENCE_LIKE_RE.match(line) is not None
            heading = _ATX_HEADING_RE.match(rest) is not None
            if column and (heading or _UNDERLINE_RE.match(rest)):
                line = _spaced(line, column)
            if index in unpaired or (heading and indent <= 3) or paragraph.underlined_by(indent, rest):
                line = f"{line[:len(line) - len(rest)]}\\{rest}"
                rest = f"\\{rest}"
            paragraph.add(line, indent, rest, fence=fence)
        escaped.append(line)
    return escaped


def escape_plain_text(text: str) -> str:
    """Escape a whole plain-text zone; its line endings are kept."""
    parts = _LINE_END_RE.split(text)
    parts[0::2] = _escape_lines(parts[0::2], 0, _Paragraph())
    return "".join(parts)


def escape_quoted_lines(quoted: list[tuple[int, str]]) -> list[str]:
    """Escape ``(depth, line)`` pairs and put ``depth`` quote markers before each line.

    A change of depth ends a fence for a Markdown reader, so each run of one
    depth is read alone. Text and list items can go on across runs. Lines come
    without trailing white space, so what is read here is what is written.
    """
    paragraph = _Paragraph()
    escaped: list[str] = []
    for depth, run in groupby(quoted, key=lambda item: item[0]):
        prefix = "> " * depth
        paragraph.enter(depth, len(prefix))
        escaped += [prefix + line if line else prefix.rstrip() for line in _escape_lines([line for _, line in run], len(prefix), paragraph)]
        paragraph.leave(depth)
    return escaped
