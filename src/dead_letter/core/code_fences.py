"""Fenced code blocks in Markdown written by the HTML converter.

One line tracker (used by the converter's own passes) and a vault that hides
each fenced block behind a one-line placeholder while the history splitting
and cleanup passes run, then puts the block back.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import TypeVar

# A fenced code block opener after any block-quote markers and list markers.
_FENCE_OPEN_RE = re.compile(
    r"(?P<prefix>(?:[ ]*+(?:>|(?:[-+*]|\d{1,9}[.)])(?=[ ]))[ ]*+)*+)[ ]*+(?P<fence>`{3,}+|~{3,}+)(?P<info>.*)"
)
# CommonMark line endings. str.splitlines() also breaks at VT, FF, \x1c-\x1e,
# \x85, U+2028 and U+2029, which a Markdown renderer keeps inside a line.
_LINE_END_RE = re.compile(r"(\r\n|\r|\n)")
# Any line a CommonMark reader could take as a fence opener under some
# container: block-quote markers, list markers, spaces and tabs, then a run
# of three backticks or tildes. Only space and tab count as whitespace.
_FENCE_LIKE_RE = re.compile(
    r"(?:[ \t>]|(?:[-+*]|\d{1,9}+[.)])(?=[ \t]))*+(?P<fence>`{3,}+|~{3,}+)(?P<info>.*)"
)
_LIST_MARKER_RE = re.compile(r"(?:[-+*]|\d{1,9}[.)])(?=[ ])")
# What may stand before a placeholder on its line: container markers only.
_CONTAINER_PREFIX_RE = re.compile(r"(?:[ ]*+(?:>|(?:[-+*]|\d{1,9}[.)])(?=[ ]))[ ]*+)*+[ ]*+")
# Private-use code points tried, in order, as the placeholder delimiter.
_MARKER_RANGES = ((0xF0000, 0xFFFFE), (0x100000, 0x10FFFE), (0xE002, 0xF900))
# Placeholder indexes are written by the vault; a longer digit run is not one.
_MAX_INDEX_DIGITS = 18


class _CodeFenceTracker:
    """Follow fenced code blocks through converter Markdown, one line at a time.

    The converter writes every code block as a fence (``code_block_style``
    is backticks; text indentation is escaped or dropped), possibly behind
    block-quote and list-item prefixes. An opener is a run of three or more
    backticks or tildes after those prefixes. A line closes the block only
    when its prefix holds the opener's number of ``>`` markers and nothing
    else but spaces, its fence starts within three columns of the opener's
    container, uses the opener's character with at least the opener's length,
    and is followed by nothing but whitespace. Doubtful lines stay inside the
    block, so a pass that skips code lines never rewrites code it misread.
    """

    __slots__ = ("_open",)

    def __init__(self) -> None:
        self._open: tuple[int, int, str, int] | None = None

    def in_code(self, line: str) -> bool:
        """Return whether *line* opens, continues or closes a fenced code block."""
        if self._open is None:
            match = _FENCE_OPEN_RE.fullmatch(line)
            if match is None:
                return False
            fence = match["fence"]
            if fence[0] == "`" and "`" in match["info"]:
                return False
            prefix = match["prefix"]
            self._open = (prefix.count(">"), len(prefix), fence[0], len(fence))
            return True
        quotes, container, char, length = self._open
        start = len(line) - len(line.lstrip(" >"))
        prefix = line[:start]
        if prefix.count(">") == quotes and container <= start <= container + 3:
            rest = line[start:]
            run = len(rest) - len(rest.lstrip(char))
            if run >= length and not rest[run:].strip(" \t"):
                self._open = None
        return True


def may_contain_fence(text: str) -> bool:
    """Cheap check: False means *text* has no fenced code block."""
    return "```" in text or "~~~" in text


def _continuation(prefix: str) -> str:
    """The prefix that continues *prefix*'s containers on a following line."""
    return _LIST_MARKER_RE.sub(lambda match: " " * len(match.group()), prefix)


def _closes(rest: str, char: str, length: int) -> bool:
    run = len(rest) - len(rest.lstrip(char))
    return run >= length and not rest[run:].strip(" \t")


@dataclass(frozen=True, slots=True)
class _Block:
    prefix: str
    source: str
    bodies: tuple[str, ...]
    endings: tuple[str, ...]
    fence: str
    closed: bool


_Z = TypeVar("_Z")


class CodeFenceVault:
    """Hide fenced code blocks behind placeholders and put them back.

    A placeholder is one line: the opener's container prefix, then the
    marker, the block index and the marker. The marker is a private-use
    character absent from every text the vault is used on, so a placeholder
    cannot be forged and no pattern of a later pass can match inside code.
    The extent hidden is never smaller than the block a CommonMark reader
    sees: it ends at a closing fence of the opener's character and length at
    the opener's column, at a line with fewer block-quote markers than the
    opener (the quote, and so the block, ends there), or at the end of the
    text. A line that leaves the container any other way, or a fence-like
    line whose reading depends on the container, makes ``protect`` return
    None: the caller then does not split the text at all.
    """

    def __init__(self, marker: str) -> None:
        self.marker = marker
        self._blocks: list[_Block] = []
        self._token_re = re.compile(re.escape(marker) + r"([0-9]+)" + re.escape(marker))

    @classmethod
    def for_texts(cls, texts: Iterable[str]) -> CodeFenceVault | None:
        """A vault whose marker occurs in none of *texts*, or None if every candidate does."""
        present: set[str] = set()
        for text in texts:
            present.update(text)
        for start, stop in _MARKER_RANGES:
            for code_point in range(start, stop):
                if chr(code_point) not in present:
                    return cls(chr(code_point))
        return None

    def protect(self, text: str) -> str | None:
        """Return *text* with each fenced block replaced by a placeholder line."""
        if not may_contain_fence(text):
            return text
        parts = _LINE_END_RE.split(text)
        lines = parts[0::2]
        endings = [*parts[1::2], ""]
        out: list[str] = []
        index = 0
        count = len(lines)
        while index < count:
            line = lines[index]
            like = _FENCE_LIKE_RE.match(line)
            if like is None or (like["fence"][0] == "`" and "`" in like["info"]):
                out += (line, endings[index])
                index += 1
                continue
            opener = _FENCE_OPEN_RE.fullmatch(line)
            if opener is None or opener.start("fence") != like.start("fence"):
                return None
            prefix = line[: opener.start("fence")]
            continuation = _continuation(prefix)
            quotes = prefix.count(">")
            char, length = opener["fence"][0], len(opener["fence"])
            bodies = [line[len(prefix):]]
            last = index
            closed = False
            following = index + 1
            while following < count:
                current = lines[following]
                if current.startswith(continuation):
                    rest = current[len(continuation):]
                    if _closes(rest, char, length):
                        bodies.append(rest)
                        last, closed = following, True
                        break
                    inner = rest.lstrip(" \t")
                    if len(inner) < len(rest) and _closes(inner, char, length):
                        # A closer or content, depending on the container column.
                        return None
                    bodies.append(rest)
                elif current.rstrip(" \t") == continuation.rstrip(" "):
                    bodies.append("")
                elif current[: len(current) - len(current.lstrip(" \t>"))].count(">") < quotes:
                    # Fewer quote markers: the quote ends, and the block with it.
                    break
                else:
                    return None
                last = following
                following += 1
            self._blocks.append(_Block(
                prefix=prefix,
                source="".join(lines[k] + endings[k] for k in range(index, last)) + lines[last],
                bodies=tuple(bodies),
                endings=tuple(endings[index:last]),
                fence=char * length,
                closed=closed,
            ))
            out += (f"{prefix}{self.marker}{len(self._blocks) - 1}{self.marker}", endings[last])
            index = last + 1
        return "".join(out)

    def _block_text(self, block: _Block, prefix: str) -> str:
        if prefix == block.prefix:
            text = block.source
        else:
            # The containers changed: every line takes the placeholder's prefix.
            continuation = _continuation(prefix)
            rows = [prefix + block.bodies[0]]
            rows += [continuation + body if body else continuation.rstrip(" ") for body in block.bodies[1:]]
            text = rows[0] + "".join(ending + row for ending, row in zip(block.endings, rows[1:]))
        if not block.closed:
            text += "\n" + _continuation(prefix) + block.fence
        return text

    def restore(self, text: str, counts: Counter[int] | None = None) -> str | None:
        """Put each block back where its placeholder line is, in one pass.

        Returns None when a placeholder was altered: text joined to its line
        other than container markers, an unknown index, or a stray marker.
        """
        if self.marker not in text:
            return text
        parts = _LINE_END_RE.split(text)
        out: list[str] = []
        for line, ending in zip(parts[0::2], [*parts[1::2], ""]):
            if self.marker not in line:
                out += (line, ending)
                continue
            match = self._token_re.search(line)
            if match is None or len(match[1]) > _MAX_INDEX_DIGITS:
                return None
            before, after = line[: match.start()], line[match.end():]
            if after.strip(" \t") or _CONTAINER_PREFIX_RE.fullmatch(before) is None:
                return None
            block_index = int(match[1])
            if block_index >= len(self._blocks):
                return None
            if counts is not None:
                counts[block_index] += 1
            out += (self._block_text(self._blocks[block_index], before), ending)
        return "".join(out)

    def _drop(self, value: str) -> str:
        """Remove placeholders from a one-line metadata value."""
        dropped = self._token_re.sub("", value)
        return " ".join(dropped.split(" ")).strip() if dropped != value else value

    def restore_zones(self, zones: list[_Z]) -> list[_Z] | None:
        """Restore every zone's content and metadata, or None to fail closed.

        Content and the ``_quoted_original`` snapshot (rendered as content by
        the quoted fallback) get their blocks back. Any other metadata value
        is a one-line field, so a placeholder there is dropped. Each block may
        appear at most once among zone contents and once among snapshots, and
        no marker may be left anywhere.
        """
        content_counts: Counter[int] = Counter()
        snapshot_counts: Counter[int] = Counter()
        restored: list[_Z] = []
        for zone in zones:
            content = self.restore(zone.content, content_counts)  # type: ignore[attr-defined]
            if content is None:
                return None
            metadata: dict[str, object] = {}
            for key, value in zone.metadata.items():  # type: ignore[attr-defined]
                if isinstance(value, str) and self.marker in value:
                    if key == "_quoted_original":
                        value = self.restore(value, snapshot_counts)
                        if value is None:
                            return None
                    else:
                        value = self._drop(value)
                        if not value:
                            continue
                metadata[key] = value
            restored.append(replace(zone, content=content, metadata=metadata))  # type: ignore[type-var]
        if any(count > 1 for count in (*content_counts.values(), *snapshot_counts.values())):
            return None
        for zone in restored:
            values = [zone.content, *zone.metadata.values()]  # type: ignore[attr-defined]
            if any(isinstance(value, str) and self.marker in value for value in values):
                return None
        return restored
