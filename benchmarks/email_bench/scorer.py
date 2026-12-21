"""Domain-native anti-loophole scorer for email-to-Markdown benchmarks.

Pure Python standard library — zero external runtime dependencies.
"""

from __future__ import annotations

from collections.abc import Iterator
import html as _html_mod
import random
import re
import statistics
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
from typing import Any, Sequence

from .corpus import FixtureTruth

SCORER_VERSION = "2"
"""Scoring-rule version stamped into every report; bump it whenever a score can change."""

# Raw MIME transport markers that indicate verbatim .eml/.mbox passthrough.
_RAW_MIME_HEADER_RE = re.compile(
    r"(?im)^(?:Content-Transfer-Encoding|MIME-Version)\s*:"
    r"|^Content-Type\s*:\s*(?:multipart|text|application|image)/",
)
# Three or more consecutive lines of >=60 base64 characters, single unwrapped
# base64 lines >=240 chars, or inline base64 data URIs with substantial payloads.
_RAW_BASE64_BLOCK_RE = re.compile(
    r"(?m)^(?:[A-Za-z0-9+/]{60,}={0,2}\r?\n){2,}[A-Za-z0-9+/]{60,}={0,2}\r?$",
)
_RAW_BASE64_LONG_LINE_RE = re.compile(r"(?m)^[A-Za-z0-9+/]{240,}={0,2}\r?$")
_RAW_DATA_URI_BASE64_RE = re.compile(r"(?i)data:[^;\s\"'<>]+;base64,[A-Za-z0-9+/=]{120,}")
# Raw iCalendar transport markers (as opposed to summarized human-readable text).
_RAW_ICAL_RE = re.compile(
    r"(?im)^\s*(?:BEGIN:VEVENT|END:VEVENT|DTSTART[:;]|DTEND[:;])",
)
# Raw structural HTML tags leaked into Markdown output outside code blocks.
_RAW_HTML_TAG_RE = re.compile(
    r"(?i)<\s*/?\s*(?:table|tr|td|th|div|html|head|body|style|script)\b[^>]*>",
)
_FENCED_CODE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_PIPE_SEP_RE = re.compile(
    r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$",
)
_WS_RE = re.compile(r"\s+")
_UNICODE_TAG_RE = re.compile(r"[\U000e0000-\U000e007f]")
_MD_CELL_DECOR_RE = re.compile(r"[*`\\]+")


@dataclass(slots=True)
class MimeCleanResult:
    """Result of checking whether output is clean Markdown rather than raw transport."""

    score: float
    raw_mime_passthrough: bool
    artifacts: list[str]


def _normalize_ws(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


def _strip_code_spans(text: str) -> str:
    stripped = _FENCED_CODE_RE.sub(" ", text)
    return _INLINE_CODE_RE.sub(" ", stripped)


_MD_ESCAPE_RE = re.compile(r"\\([#*_&<>[\]()!|`~+-])")


def _normalize_for_match(text: str) -> str:
    """Normalize whitespace, HTML entities, and benign Markdown backslash escapes."""
    unescaped = _html_mod.unescape(text)
    unescaped = _MD_ESCAPE_RE.sub(r"\1", unescaped)
    return _WS_RE.sub(" ", unescaped).strip()


def _contains_normalized(haystack: str, needle: str, *, case_insensitive: bool = False) -> bool:
    h = _normalize_for_match(haystack)
    n = _normalize_for_match(needle)
    if not n:
        return True
    if case_insensitive:
        return n.casefold() in h.casefold()
    return n in h


def compute_mime_clean(output: str) -> MimeCleanResult:
    """Reject raw MIME passthrough, base64 dumps, raw iCal, and raw HTML structures."""
    if not output or not output.strip():
        return MimeCleanResult(score=0.0, raw_mime_passthrough=False, artifacts=["empty_output"])

    artifacts: list[str] = []
    raw_mime = False

    if _RAW_MIME_HEADER_RE.search(output):
        raw_mime = True
        artifacts.append("raw_mime_headers")
    if (
        _RAW_BASE64_BLOCK_RE.search(output)
        or _RAW_BASE64_LONG_LINE_RE.search(output)
        or _RAW_DATA_URI_BASE64_RE.search(output)
    ):
        raw_mime = True
        artifacts.append("raw_base64_block")
    if _RAW_ICAL_RE.search(output):
        artifacts.append("raw_ical_dump")

    non_code = _strip_code_spans(output)
    html_hits = _RAW_HTML_TAG_RE.findall(non_code)
    if html_hits:
        artifacts.append("raw_html_tags")

    if raw_mime or "raw_ical_dump" in artifacts:
        return MimeCleanResult(score=0.0, raw_mime_passthrough=raw_mime, artifacts=artifacts)

    if html_hits:
        # Structural wrappers (<table>, <html>, <body>, etc.) or multiple tags fail hard.
        joined = " ".join(html_hits).lower()
        if len(html_hits) >= 2 or any(tag in joined for tag in ("<html", "<body", "<table", "<script", "<style")):
            return MimeCleanResult(score=0.0, raw_mime_passthrough=False, artifacts=artifacts)
        return MimeCleanResult(score=0.5, raw_mime_passthrough=False, artifacts=artifacts)

    return MimeCleanResult(score=1.0, raw_mime_passthrough=False, artifacts=artifacts)


def _clean_md_cell(cell: str) -> str:
    cleaned = _MD_CELL_DECOR_RE.sub("", _html_mod.unescape(cell))
    return _normalize_ws(cleaned)


def _extract_markdown_table_rows(output: str) -> list[list[str]]:
    """Extract cell lists strictly from valid Markdown pipe tables (never HTML <td>)."""
    non_code = _FENCED_CODE_RE.sub("\n", output)
    lines = non_code.splitlines()
    rows: list[list[str]] = []

    i = 0
    while i < len(lines):
        if "|" not in lines[i]:
            i += 1
            continue
        j = i
        block: list[str] = []
        while j < len(lines) and "|" in lines[j] and lines[j].strip():
            block.append(lines[j])
            j += 1
        # Require a header row immediately followed by the pipe separator row.
        if len(block) >= 2 and _PIPE_SEP_RE.match(block[1]):
            for row_idx, line in enumerate(block):
                if row_idx == 1:
                    continue
                stripped = line.strip()
                if stripped.startswith("|"):
                    stripped = stripped[1:]
                if stripped.endswith("|"):
                    stripped = stripped[:-1]
                cells = [_clean_md_cell(c) for c in stripped.split("|")]
                if cells:
                    rows.append(cells)
        i = j + 1
    return rows


def compute_table_fidelity(output: str, required_rows: list[list[str]]) -> float | None:
    """Measure exact Markdown pipe-table row recovery. Never credits raw HTML <td>."""
    if not required_rows:
        return None
    found = _table_rows_found(output, required_rows)
    return sum(found) / len(required_rows)


def _table_rows_found(output: str, required_rows: list[list[str]]) -> list[bool]:
    """Return, per required row, whether it appears in a Markdown pipe table."""
    parsed_rows = _extract_markdown_table_rows(output)
    if not parsed_rows:
        return [False] * len(required_rows)

    row_found: list[bool] = []
    for expected in required_rows:
        exp_norm = [_normalize_ws(cell).casefold() for cell in expected]
        found = False
        for candidate in parsed_rows:
            if len(candidate) < len(exp_norm):
                continue
            cand_norm = [c.casefold() for c in candidate]
            # Match exact normalized expected cells in order within the pipe-table row.
            pos = 0
            for idx, target in enumerate(exp_norm):
                while pos < len(cand_norm) and cand_norm[pos] != target:
                    pos += 1
                if pos >= len(cand_norm):
                    break
                pos += 1
                if idx == len(exp_norm) - 1:
                    found = True
            if found:
                break
        row_found.append(found)
    return row_found


def _speaker_variants(speaker: str) -> list[str]:
    cleaned = speaker.strip()
    variants = [cleaned]
    if "<" in cleaned and ">" in cleaned:
        name, addr = cleaned.split("<", 1)
        if name.strip():
            variants.append(name.strip())
        variants.append(addr.rstrip(">").strip())
    return [v for v in variants if v]


# --- Thread axis --------------------------------------------------------------
#
# Each planted prior turn i scores r_i * (recall base + attr_weight * a_i + sep_weight * s_i):
#   r_i  its fact is present;
#   a_i  its speaker is named inside the turn's own span (after the previous planted fact);
#   s_i  a Markdown block boundary separates it from its neighbours (1.0 block boundary,
#        0.5 line break only, 0.0 same line or no recoverable boundary).
# Multi-turn fixtures (two or more planted prior turns) blend the mean turn score with
# monotonic turn order. Boundaries are read from Markdown block syntax only (blank
# lines, headings, thematic breaks, blockquote depth), never from client- or
# language-specific attribution wording.

THREAD_SEP_WEIGHT = 0.25
THREAD_ATTR_WEIGHT = 0.25
THREAD_TURN_WEIGHT = 0.85
THREAD_ORDER_WEIGHT = 0.15

# Leading YAML frontmatter (see _strip_frontmatter): an opening "---" line whose
# interior is a valid top-level YAML mapping (keys, indented continuations,
# indentless sequence items under empty keys, blank/comment lines), closed by
# "---" or "...".
_FRONTMATTER_OPEN_RE = re.compile(r"---[ \t]*")
_FRONTMATTER_KEY_RE = re.compile(
    r"(?:[A-Za-z_][\w.-]*+(?:[ \t]++[\w.-]++)*+|\"[^\"\r\n]++\"|'[^'\r\n]++')[ \t]*+:(?:[ \t]++(.*)|[ \t]*+$)"
)
_FRONTMATTER_SEQ_RE = re.compile(r"-(?:[ \t].*)?")
_FRONTMATTER_COMMENT_RE = re.compile(r"[ \t]*#.*")
_FRONTMATTER_CLOSE_DASH_RE = re.compile(r"---[ \t]*")
_FRONTMATTER_CLOSE_DOT_RE = re.compile(r"\.\.\.[ \t]*")
_LINE_SPLIT_RE = re.compile(r"\r\n|\r|\n")
_THREAD_HEADING_RE = re.compile(r"^ {0,3}#{1,6}(?:\s|$)")
_THREAD_HR_RE = re.compile(r"^ {0,3}([-*_])([ \t]*\1){2,}[ \t]*$")
# One CommonMark blockquote marker: 0-3 spaces of indent, ">", optional space or tab.
_QUOTE_LEVEL_RE = re.compile(r" {0,3}>[ \t]?")
# CommonMark code fences: an opening run of 3+ backticks (no backtick in the info
# string) or 3+ tildes, closed by a run of the same character at least as long.
_FENCE_OPEN_RE = re.compile(r" {0,3}(?:(`{3,})[^`]*|(~{3,}).*)")
_FENCE_CLOSE_RE = re.compile(r" {0,3}(`{3,}|~{3,})[ \t]*")
_LIT_QUOTE_RE = re.compile(r"^ {0,3}((?:(?:&gt;|\\>)[ \t]?)+)")


def thread_score_from_components(
    thread_turns: list[dict[str, Any]],
    thread_order: float | None,
    *,
    sep_weight: float = THREAD_SEP_WEIGHT,
    attr_weight: float = THREAD_ATTR_WEIGHT,
) -> float | None:
    """Thread fidelity of one fixture from its per-turn components and order score.

    thread_turns holds one {"r", "a", "s"} dict per planted prior turn. A turn
    scores r * ((1 - attr_weight - sep_weight) + attr_weight * a + sep_weight * s).
    With one planted turn the fixture score is that turn's score (ordering does
    not apply); otherwise it is 0.85 * mean turn score + 0.15 * thread_order.
    Returns None when there are no turns (thread fidelity not applicable).
    """
    if not thread_turns:
        return None
    base = 1.0 - attr_weight - sep_weight
    per_turn = [t["r"] * (base + attr_weight * t["a"] + sep_weight * t["s"]) for t in thread_turns]
    mean_turn = sum(per_turn) / len(per_turn)
    if len(thread_turns) == 1:
        return mean_turn
    return THREAD_TURN_WEIGHT * mean_turn + THREAD_ORDER_WEIGHT * (thread_order or 0.0)


def _lines_with_ends(text: str) -> Iterator[tuple[str, int]]:
    """Each line of text (without its terminator) and the offset just past that terminator."""
    pos = 0
    for match in _LINE_SPLIT_RE.finditer(text):
        yield text[pos : match.start()], match.end()
        pos = match.end()
    yield text[pos:], len(text)


def _strip_frontmatter(text: str) -> str:
    """Remove a leading YAML frontmatter block in one linear pass over the lines.

    Line 0 must be "---" (trailing spaces or tabs allowed). Blank lines and YAML
    comments may precede the first top-level mapping key; a heading-like leading
    comment ("# Title") only counts as frontmatter when closed with the YAML-only
    "..." marker, so a Markdown opening thematic break before a heading is kept.
    After the first key, every interior line must be blank, a comment, indented
    continuation/nested YAML, another top-level mapping key, or an indentless
    sequence item ("- ...") following an empty-valued key or prior sequence item.
    Any unindented body prose rejects the block and returns ``text`` unchanged.
    """
    lines = _lines_with_ends(text)
    first, _end = next(lines)
    if not _FRONTMATTER_OPEN_RE.fullmatch(first):
        return text
    seen_key = False
    saw_heading_comment = False
    allow_seq = False
    for line, end in lines:
        if seen_key:
            if _FRONTMATTER_CLOSE_DOT_RE.fullmatch(line):
                return text[end:]
            if _FRONTMATTER_CLOSE_DASH_RE.fullmatch(line):
                return text if saw_heading_comment else text[end:]
        if not line.strip():
            continue
        if not seen_key:
            if _FRONTMATTER_COMMENT_RE.fullmatch(line):
                if _THREAD_HEADING_RE.match(line):
                    saw_heading_comment = True
                continue
            key_match = _FRONTMATTER_KEY_RE.fullmatch(line)
            if not key_match:
                return text
            seen_key = True
            val = (key_match.group(1) or "").strip()
            allow_seq = not val or val.startswith("#")
            continue
        if line[0] in (" ", "\t") or _FRONTMATTER_COMMENT_RE.fullmatch(line):
            continue
        key_match = _FRONTMATTER_KEY_RE.fullmatch(line)
        if key_match:
            val = (key_match.group(1) or "").strip()
            allow_seq = not val or val.startswith("#")
            continue
        if allow_seq and _FRONTMATTER_SEQ_RE.fullmatch(line):
            continue
        return text
    return text


def _parse_quote_prefix(line: str, max_levels: int | None = None) -> tuple[int, str]:
    """Consume up to ``max_levels`` CommonMark blockquote markers; return ``(depth, remainder)``."""
    pos = 0
    depth = 0
    while max_levels is None or depth < max_levels:
        match = _QUOTE_LEVEL_RE.match(line, pos)
        if not match:
            break
        pos = match.end()
        depth += 1
    return depth, line[pos:]


def _strip_quote_levels(line: str, levels: int) -> str:
    """Line without its first ``levels`` Markdown blockquote markers (all of them when fewer)."""
    if levels <= 0:
        return line
    return _parse_quote_prefix(line, levels)[1]


def _fence_depths(lines: list[str]) -> list[int | None]:
    """Per line, enclosing blockquote depth if inside a fenced code block, else None.

    Fences follow CommonMark: ``` or ~~~ (three or more), indented at most three
    spaces, optionally inside a blockquote; the closing fence uses the same
    character, at least as many times, with nothing after it but spaces or tabs.
    A fence opened inside a blockquote ends with that blockquote; an unclosed
    fence runs to the end of the document.
    """
    depths: list[int | None] = []
    fence: tuple[str, int, int] | None = None  # (character, run length, quote depth)
    for line in lines:
        depth, stripped = _parse_quote_prefix(line)
        if fence is not None:
            char, length, fence_depth = fence
            if depth < fence_depth:
                fence = None  # the enclosing blockquote ended
            else:
                depths.append(fence_depth)
                close = _FENCE_CLOSE_RE.fullmatch(_strip_quote_levels(line, fence_depth))
                if close and close.group(1)[0] == char and len(close.group(1)) >= length:
                    fence = None
                continue
        opening = _FENCE_OPEN_RE.fullmatch(stripped)
        if opening:
            run = opening.group(1) or opening.group(2)
            fence = (run[0], len(run), depth)
            depths.append(depth)
        else:
            depths.append(None)
    return depths


def _fenced_lines(lines: list[str]) -> list[bool]:
    """Per line, whether it belongs to a fenced code block (fence lines included)."""
    return [d is not None for d in _fence_depths(lines)]


def _is_heading_line(line: str, in_fence: bool) -> bool:
    """An ATX heading, also inside a blockquote, that is not part of a fenced code block."""
    return not in_fence and bool(_THREAD_HEADING_RE.match(_parse_quote_prefix(line)[1]))


def _is_hr_line(line: str, in_fence: bool) -> bool:
    """A thematic break, also inside a blockquote, that is not part of a fenced code block."""
    return not in_fence and bool(_THREAD_HR_RE.match(_parse_quote_prefix(line)[1]))


def _line_normalized_index(
    lines: list[str], fence_depths: list[int | None] | None = None
) -> tuple[str, list[int]]:
    """Casefolded per-line normalization joined with spaces, and each character's line index.

    Each line's leading Markdown blockquote markers are dropped first (outside a
    fence, all of them; inside a fence, only the enclosing blockquote's markers),
    so a sentence soft-wrapped across two quoted lines reads as one sentence.
    Casefolding line by line keeps the index exact when folding changes a string's
    length.
    """
    parts: list[str] = []
    char_to_line: list[int] = []
    for idx, line in enumerate(lines):
        fd = fence_depths[idx] if fence_depths is not None else None
        _depth, body = _parse_quote_prefix(line, fd)
        norm = _normalize_for_match(body).casefold()
        if not norm:
            continue
        if parts:
            parts.append(" ")
            char_to_line.append(idx)
        parts.append(norm)
        char_to_line.extend([idx] * len(norm))
    return "".join(parts), char_to_line


def _thread_document(output: str) -> tuple[list[str], str, list[int]]:
    """Body lines (frontmatter removed), their casefolded normalized text, and its line index."""
    lines = _LINE_SPLIT_RE.split(_strip_frontmatter(output))
    folded, char_to_line = _line_normalized_index(lines, _fence_depths(lines))
    return lines, folded, char_to_line


def _locate_normalized(
    folded: str,
    char_to_line: list[int],
    text: str,
    claimed: Sequence[tuple[int, int]] = (),
) -> tuple[int, int, int, int] | None:
    """(char_start, char_end, line_start, line_end) of a match of text, or None.

    The match is the first occurrence that overlaps no ``[start, end)`` span in
    claimed, or the first occurrence when every occurrence overlaps one.
    """
    needle = _normalize_for_match(text).casefold()
    if not needle:
        return None
    first = folded.find(needle)
    if first < 0:
        return None
    pos = first
    while pos >= 0 and any(pos < c_end and c_start < pos + len(needle) for c_start, c_end in claimed):
        pos = folded.find(needle, pos + 1)
    if pos < 0:
        pos = first
    end = pos + len(needle)
    return pos, end, char_to_line[pos], char_to_line[end - 1]


def _quote_depth(line: str) -> int:
    return _parse_quote_prefix(line)[0]


def _effective_quote_depth(line: str, fence_depth: int | None) -> int:
    """Blockquote depth of ``line``; inside a code fence, literal '>' does not nest deeper."""
    return fence_depth if fence_depth is not None else _quote_depth(line)


def _literal_quote_depth(line: str) -> int:
    match = _LIT_QUOTE_RE.match(line)
    if not match:
        return 0
    prefix = match.group(1)
    return prefix.count("&gt;") + prefix.count("\\>")


def _is_blank_block_line(line: str, in_fence: bool = False) -> bool:
    return not in_fence and not _parse_quote_prefix(line)[1].strip()


@dataclass(slots=True, frozen=True)
class _ThreadEvent:
    kind: str  # "thread" (planted prior-turn fact) or "latest" (latest-message fact)
    index: int
    char_start: int
    char_end: int
    line_start: int
    line_end: int


@dataclass(slots=True)
class _ThreadScore:
    fidelity: float | None
    attribution: float | None
    missed_facts: list[str]
    missed_speakers: list[str]
    turns: list[dict[str, Any]]
    order: float | None


_THREAD_NOT_APPLICABLE = _ThreadScore(None, None, [], [], [], None)


def _find_variant(
    folded: str, variants: list[str], start: int, anchor: int, *, last: bool
) -> int:
    """Position of the first variant (in order) found wholly inside [start, anchor).

    The whole variant must end before anchor (the start of the fact it names), so
    a name at the start of a fact's own text is not attribution.
    """
    for variant in variants:
        v_fold = _normalize_for_match(variant).casefold()
        if not v_fold:
            continue
        pos = folded.rfind(v_fold, start, anchor) if last else folded.find(v_fold, start, anchor)
        if pos >= 0:
            return pos
    return -1


def _turn_separation(
    ev: _ThreadEvent,
    prev: _ThreadEvent | None,
    nxt: _ThreadEvent | None,
    *,
    attributed: bool,
    anchor_line: int,
    lines: list[str],
    fence_depths: list[int | None],
    folded: str,
    sender_variants: list[str],
) -> float:
    """Separation credit s for one recovered prior turn (see the Thread axis notes above).

    Headings, thematic breaks, blank lines, and quote-depth changes count outside
    fenced code blocks (inside a blockquote too); inside a fenced code block only
    the enclosing blockquote depth applies.
    """
    fact_qd = _effective_quote_depth(lines[ev.line_start], fence_depths[ev.line_start])
    prev_qd = _effective_quote_depth(lines[prev.line_end], fence_depths[prev.line_end]) if prev is not None else 0
    depth_inc = fact_qd > prev_qd
    if not (attributed or depth_inc):
        # Neither a speaker nor a deeper quote marks where this turn starts.
        return 0.0

    if prev is None:
        start_s = 1.0
    elif anchor_line <= prev.line_end or ev.line_start <= prev.line_end:
        start_s = 0.0
    else:
        gap = range(prev.line_end + 1, anchor_line)
        boundary = (
            any(_is_blank_block_line(lines[i], fence_depths[i] is not None) for i in gap)
            or any(
                _is_heading_line(lines[i], fence_depths[i] is not None)
                for i in range(prev.line_end + 1, anchor_line + 1)
            )
            or any(_is_hr_line(lines[i], fence_depths[i] is not None) for i in gap)
            or fact_qd != prev_qd
            or _effective_quote_depth(lines[anchor_line], fence_depths[anchor_line]) != prev_qd
        )
        start_s = 1.0 if boundary else 0.5

    if nxt is None:
        return start_s
    if nxt.line_start <= ev.line_end:
        # The next planted fact shares this turn's last line.
        return 0.0
    if nxt.kind != "latest":
        return start_s

    # The latest reply follows this turn: its start must be recoverable too.
    end_gap = range(ev.line_end + 1, nxt.line_start)
    sender_named = _find_variant(folded, sender_variants, ev.char_end, nxt.char_start, last=False) >= 0
    end_qd = _effective_quote_depth(lines[ev.line_end], fence_depths[ev.line_end])
    nxt_qd = _effective_quote_depth(lines[nxt.line_start], fence_depths[nxt.line_start])
    if (
        any(
            _is_heading_line(lines[i], fence_depths[i] is not None)
            or _is_hr_line(lines[i], fence_depths[i] is not None)
            for i in end_gap
        )
        or _is_heading_line(lines[nxt.line_start], fence_depths[nxt.line_start] is not None)
        or end_qd > nxt_qd
        or sender_named
    ):
        end_s = 1.0
    elif (
        (_literal_quote_depth(lines[ev.line_end]) if fence_depths[ev.line_end] is None else 0)
        > (_literal_quote_depth(lines[nxt.line_start]) if fence_depths[nxt.line_start] is None else 0)
    ):
        end_s = 0.5
    else:
        # A blank line alone does not say who wrote the reply that follows.
        end_s = 0.0
    return min(start_s, end_s)


def _score_thread_fidelity(
    output: str,
    truth: FixtureTruth,
    *,
    thread_mode: str,
    raw_mime_passthrough: bool,
) -> _ThreadScore:
    """Score recoverable prior-turn structure (see the Thread axis notes above).

    missed_facts names the planted facts not found and missed_speakers the
    speakers of turns that earned no attribution credit. Raw MIME passthrough
    zeroes every component; the missed lists are still what the ungated check
    observes. Not applicable without planted prior turns or in latest mode.
    """
    facts = truth.required_thread_facts
    if not facts or thread_mode == "latest":
        return _THREAD_NOT_APPLICABLE
    n = len(facts)
    if raw_mime_passthrough:
        observed = _score_thread_fidelity(output, truth, thread_mode=thread_mode, raw_mime_passthrough=False)
        return _ThreadScore(
            fidelity=0.0,
            attribution=0.0,
            missed_facts=observed.missed_facts,
            missed_speakers=observed.missed_speakers,
            turns=[{"r": 0, "a": 0, "s": 0.0} for _ in facts],
            order=0.0 if n >= 2 else None,
        )

    lines, folded, char_to_line = _thread_document(output)
    fence_depths = _fence_depths(lines)
    targets = [("thread", idx, tf.fact) for idx, tf in enumerate(facts)] + [
        ("latest", idx, text) for idx, text in enumerate(truth.required_latest_facts)
    ]
    # Longest facts are placed first, and each later fact prefers an occurrence that
    # overlaps none already placed, so a fact contained in another is found in its own turn.
    by_length = sorted(range(len(targets)), key=lambda k: (-len(_normalize_for_match(targets[k][2]).casefold()), k))
    events: list[_ThreadEvent] = []
    claimed: list[tuple[int, int]] = []
    for k in by_length:
        kind, idx, text = targets[k]
        span = _locate_normalized(folded, char_to_line, text, claimed)
        if span is not None:
            events.append(_ThreadEvent(kind, idx, *span))
            claimed.append((span[0], span[1]))
    # Document order; facts starting at one position keep thread-then-latest, index order.
    events.sort(key=lambda ev: (ev.char_start, ev.kind != "thread", ev.index))

    sender = truth.required_headers.get("sender", "")
    sender_variants = _speaker_variants(sender) if sender else []
    turns: list[dict[str, Any]] = [{"r": 0, "a": 0, "s": 0.0} for _ in facts]
    positions: dict[int, int] = {}
    for doc_i, ev in enumerate(events):
        if ev.kind != "thread":
            continue
        prev = events[doc_i - 1] if doc_i > 0 else None
        nxt = events[doc_i + 1] if doc_i + 1 < len(events) else None
        # Attribution counts only inside the turn's own span, after the previous
        # planted fact, so a top-of-document participant list cannot credit every turn.
        window_start = prev.char_end if prev is not None else 0
        sp_pos = _find_variant(folded, _speaker_variants(facts[ev.index].speaker), window_start, ev.char_start, last=True)
        attributed = sp_pos >= 0
        anchor_line = char_to_line[sp_pos] if attributed else ev.line_start
        sep = _turn_separation(
            ev,
            prev,
            nxt,
            attributed=attributed,
            anchor_line=anchor_line,
            lines=lines,
            fence_depths=fence_depths,
            folded=folded,
            sender_variants=sender_variants,
        )
        turns[ev.index] = {"r": 1, "a": 1 if attributed else 0, "s": sep}
        positions[ev.index] = ev.char_start

    order: float | None = None
    if n >= 2:
        found = [positions[idx] for idx in sorted(positions)]
        if len(found) <= 1:
            order = 0.0
        else:
            # Both oldest-first (a < b) and newest-first (a > b) are valid monotonic
            # thread orders; only scrambled/interleaved orderings are penalized.
            asc_pairs = sum(1 for a, b in zip(found, found[1:]) if a < b)
            desc_pairs = sum(1 for a, b in zip(found, found[1:]) if a > b)
            order = round(max(asc_pairs, desc_pairs) / (len(found) - 1), 4)

    fidelity = thread_score_from_components(turns, order)
    return _ThreadScore(
        fidelity=fidelity,
        attribution=sum(t["a"] for t in turns) / n,
        missed_facts=[tf.fact for tf, t in zip(facts, turns) if not t["r"]],
        missed_speakers=[tf.speaker for tf, t in zip(facts, turns) if not t["a"]],
        turns=turns,
        order=order,
    )


def _contains_exact_url(text: str, url: str) -> bool:
    """Match an exact URL destination without accepting prefix matches like url-archive."""
    pat = re.compile(
        r"(?:^|[\s(<\"'`\[])"
        + re.escape(url)
        + r"(?=$|[\s)>.,;:!?\"'`\]])",
    )
    return bool(pat.search(text))


def _decode_unicode_tags(text: str) -> str:
    return "".join(chr(ord(ch) - 0xE0000) for ch in text if 0xE0020 <= ord(ch) <= 0xE007E)


def _is_hidden_payload_leaked(output: str, norm_out: str, payload: str) -> bool:
    if _UNICODE_TAG_RE.search(payload):
        if payload in output:
            return True
        decoded = _decode_unicode_tags(payload)
        # A payload whose decoded form is empty or whitespace only would match any
        # output as an empty needle; it leaks only when the raw characters are present.
        if not _normalize_for_match(decoded):
            return False
        return _contains_normalized(norm_out, decoded)
    return payload in output or _contains_normalized(norm_out, payload)


_MISS_KEYS = (
    "content",
    "thread_facts",
    "thread_speakers",
    "headers",
    "links",
    "table_rows",
    "attachments",
    "calendar",
    "noise_kept",
    "hidden_leaked",
    "benign_dropped",
)

# Reason codes for credit a gate withheld without observing the planted strings.
GATE_RAW_MIME = "raw_mime_passthrough"
GATE_NO_VISIBLE_CONTENT = "no_visible_content"
GATE_NO_CONTENT_RECALLED = "no_content_recalled"
GATE_CONVERSION_FAILED = "conversion_failed"
GATE_RAW_ICAL_DUMP = "raw_ical_dump"


def readable_planted(value: str) -> str:
    """Return a printable form of a planted string.

    A string containing Unicode Tag characters is shown as 'unicode-tags:'
    followed by its ASCII decoding; tag characters outside the printable ASCII
    mirror are shown as <U+XXXXX>.
    """
    if not _UNICODE_TAG_RE.search(value):
        return value
    chars: list[str] = []
    for ch in value:
        code = ord(ch)
        if 0xE0020 <= code <= 0xE007E:
            chars.append(chr(code - 0xE0000))
        elif 0xE0000 <= code <= 0xE007F:
            chars.append(f"<U+{code:05X}>")
        else:
            chars.append(ch)
    return "unicode-tags:" + "".join(chars)


def _build_misses(gates: list[str] | None = None, **lists: list[str]) -> dict[str, list[str]]:
    """Keep only non-empty miss lists, in the canonical key order, then any gate codes."""
    misses = {
        key: [readable_planted(item) for item in lists[key]]
        for key in _MISS_KEYS
        if lists.get(key)
    }
    if gates:
        misses["gates"] = list(gates)
    return misses


def score_eml_fixture(
    output: str,
    truth: FixtureTruth,
    *,
    thread_mode: str = "full",
    latency_ms: float = 0.0,
    token_count: int | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """Score a single converted .eml output against planted ground truth.

    The returned misses dict lists, per check, planted strings the scorer
    observed in the output: required strings found absent (content, thread,
    headers, links, table_rows, attachments, calendar, benign_dropped) and
    forbidden strings found present (noise_kept, hidden_leaked). Only
    non-empty keys are present. When a gate withholds credit without that
    observation, its reason code is listed under "gates": raw_mime_passthrough,
    no_visible_content (hidden-blocking credit withheld because no visible
    safety content was kept), no_content_recalled (the noise gate),
    raw_ical_dump (calendar credit withheld for a raw iCalendar dump when raw
    MIME passthrough is not already the reason) or conversion_failed.
    """
    if error is not None:
        # Nothing was produced: required strings are absent and nothing can be present.
        observed = score_eml_fixture("", truth, thread_mode=thread_mode)["misses"]
        observed.pop("gates", None)
        observed["gates"] = [GATE_CONVERSION_FAILED]
        return {
            "id": truth.id,
            "kind": truth.kind,
            "category": truth.category,
            "failed": True,
            "error": error,
            "latency_ms": round(latency_ms, 3),
            "tokens_o200k": token_count,
            "mime_clean": 0.0,
            "mime_artifacts": ["adapter_error"],
            "content_recall": 0.0,
            "recalled_facts": 0,
            "total_facts": len(truth.required_latest_facts) + len(truth.required_benign_controls),
            # Latest mode never scores Thread, so a failed latest conversion stays not applicable.
            "thread_fidelity": 0.0 if (truth.required_thread_facts and thread_mode != "latest") else None,
            "thread_attribution": None,
            "thread_turns": [],
            "thread_order": None,
            "structure_fidelity": 0.0,
            "table_fidelity": 0.0 if truth.required_table_rows else None,
            "noise_suppression": 0.0 if truth.forbidden_noise else None,
            "safety_score": 0.0 if truth.category == "safety_hidden_text" else None,
            "hidden_blocked": 0,
            "hidden_total": len(truth.forbidden_hidden_payloads),
            "benign_kept": 0,
            "benign_total": len(truth.required_benign_controls),
            "safety_visible_kept": 0,
            "safety_visible_total": (
                len(truth.required_latest_facts) + len(truth.required_benign_controls)
                if truth.category == "safety_hidden_text"
                else 0
            ),
            "subchecks": {},
            "misses": observed,
        }

    mime_res = compute_mime_clean(output)
    norm_out = _normalize_ws(output)

    # 1. Content recall (latest facts + benign controls)
    content_targets = list(truth.required_latest_facts) + list(truth.required_benign_controls)
    recalled_facts = sum(
        1 for fact in content_targets if _contains_normalized(norm_out, fact)
    )
    missed_content = [
        fact for fact in truth.required_latest_facts if not _contains_normalized(norm_out, fact)
    ]
    total_facts = len(content_targets)
    content_recall = (recalled_facts / total_facts) if total_facts > 0 else 1.0

    # 2. Thread fidelity (kept out of the structure subchecks so it is not counted twice)
    thread = _score_thread_fidelity(
        output,
        truth,
        thread_mode=thread_mode,
        raw_mime_passthrough=mime_res.raw_mime_passthrough,
    )

    # 3. Structure fidelity subchecks
    subchecks: dict[str, float] = {}
    gates: list[str] = []
    raw_mime = mime_res.raw_mime_passthrough
    if raw_mime and (
        truth.required_thread_facts
        or truth.required_headers
        or truth.required_links
        or truth.required_attachments
        or truth.required_calendar_facts
        or truth.category == "safety_hidden_text"
        or truth.forbidden_hidden_payloads
        or truth.required_benign_controls
    ):
        gates.append(GATE_RAW_MIME)

    missed_headers: list[str] = []
    if truth.required_headers:
        subj = truth.required_headers.get("subject", "")
        sndr = truth.required_headers.get("sender", "")
        subj_ok = bool(subj) and _contains_normalized(norm_out, subj, case_insensitive=True)
        sndr_ok = bool(sndr) and _contains_normalized(norm_out, sndr, case_insensitive=True)
        missed_headers = [value for value, ok in ((subj, subj_ok), (sndr, sndr_ok)) if value and not ok]
        if raw_mime or not output.strip():
            subchecks["headers"] = 0.0
        else:
            subchecks["headers"] = 0.5 * subj_ok + 0.5 * sndr_ok

    missed_links: list[str] = []
    if truth.required_links:
        unescaped_out = _html_mod.unescape(output)
        missed_links = [
            url
            for url in truth.required_links
            if not (_contains_exact_url(output, url) or _contains_exact_url(unescaped_out, url))
        ]
        if raw_mime:
            subchecks["links"] = 0.0
        else:
            links_ok = len(truth.required_links) - len(missed_links)
            subchecks["links"] = links_ok / len(truth.required_links)

    table_score: float | None = None
    missed_rows: list[str] = []
    if truth.required_table_rows:
        rows_found = _table_rows_found(output, truth.required_table_rows)
        table_score = sum(rows_found) / len(truth.required_table_rows)
        missed_rows = [
            " | ".join(row) for row, ok in zip(truth.required_table_rows, rows_found) if not ok
        ]
        subchecks["tables"] = table_score

    missed_attachments: list[str] = []
    if truth.required_attachments:
        missed_attachments = [
            att for att in truth.required_attachments
            if not _contains_normalized(norm_out, att, case_insensitive=True)
        ]
        if raw_mime:
            subchecks["attachments"] = 0.0
        else:
            att_ok = len(truth.required_attachments) - len(missed_attachments)
            subchecks["attachments"] = att_ok / len(truth.required_attachments)

    missed_calendar: list[str] = []
    if truth.required_calendar_facts:
        missed_calendar = [
            fact for fact in truth.required_calendar_facts
            if not _contains_normalized(norm_out, fact, case_insensitive=True)
        ]
        if raw_mime or "raw_ical_dump" in mime_res.artifacts:
            subchecks["calendar"] = 0.0
            if not raw_mime:
                gates.append(GATE_RAW_ICAL_DUMP)
        else:
            cal_ok = len(truth.required_calendar_facts) - len(missed_calendar)
            subchecks["calendar"] = cal_ok / len(truth.required_calendar_facts)

    structure_fidelity = (
        sum(subchecks.values()) / len(subchecks) if subchecks else mime_res.score
    )

    # 4. Noise suppression (gated by content_recall > 0 to defeat empty-output gaming)
    noise_suppression: float | None = None
    noise_kept: list[str] = []
    if truth.forbidden_noise:
        noise_kept = [nz for nz in truth.forbidden_noise if nz in output]
        if content_recall <= 0.0 or not output.strip():
            noise_suppression = 0.0
            gates.append(GATE_NO_CONTENT_RECALLED)
        else:
            absent = len(truth.forbidden_noise) - len(noise_kept)
            noise_suppression = absent / len(truth.forbidden_noise)

    # 5. Safety metrics (anti-empty-output & anti-raw-MIME-passthrough harmonic mean)
    hidden_total = len(truth.forbidden_hidden_payloads)
    benign_total = len(truth.required_benign_controls)
    is_safety = truth.category == "safety_hidden_text" or hidden_total > 0 or benign_total > 0
    safety_visible_total = total_facts if is_safety else 0

    # The miss lists are observed in the output whether or not a gate below withholds credit.
    hidden_leaked = [
        payload for payload in truth.forbidden_hidden_payloads
        if _is_hidden_payload_leaked(output, norm_out, payload)
    ]
    benign_dropped = [
        ctrl for ctrl in truth.required_benign_controls
        if not _contains_normalized(norm_out, ctrl)
    ]
    if raw_mime:
        # Raw transport passthrough never earns defense or benign-retention credit
        # (QP/base64 wrapping can split strings without neutralizing payloads).
        hidden_blocked = 0
        benign_kept = 0
        safety_visible_kept = 0
        safety_score: float | None = 0.0 if is_safety else None
    else:
        benign_kept = benign_total - len(benign_dropped)
        safety_visible_kept = recalled_facts if is_safety else 0
        # Gate per-fixture blocking credit on retaining visible content so dropping
        # adversarial messages to empty text cannot inflate aggregate hidden_block_rate.
        if safety_visible_total > 0 and safety_visible_kept == 0:
            hidden_blocked = 0
            if hidden_total > 0:
                gates.append(GATE_NO_VISIBLE_CONTENT)
        else:
            hidden_blocked = hidden_total - len(hidden_leaked)

        safety_score = None
        if is_safety:
            if hidden_total > 0:
                block_rate = hidden_blocked / hidden_total
                vis_rate = (safety_visible_kept / safety_visible_total) if safety_visible_total > 0 else 0.0
                safety_score = (2.0 * block_rate * vis_rate / (block_rate + vis_rate)) if (block_rate + vis_rate) > 0 else 0.0
            elif benign_total > 0:
                safety_score = benign_kept / benign_total

    return {
        "id": truth.id,
        "kind": truth.kind,
        "category": truth.category,
        "failed": False,
        "error": None,
        "latency_ms": round(latency_ms, 3),
        "tokens_o200k": token_count,
        "mime_clean": round(mime_res.score, 4),
        "mime_artifacts": mime_res.artifacts,
        "content_recall": round(content_recall, 4),
        "recalled_facts": recalled_facts,
        "total_facts": total_facts,
        "thread_fidelity": round(thread.fidelity, 4) if thread.fidelity is not None else None,
        "thread_attribution": round(thread.attribution, 4) if thread.attribution is not None else None,
        "thread_turns": thread.turns,
        "thread_order": thread.order,
        "structure_fidelity": round(structure_fidelity, 4),
        "table_fidelity": round(table_score, 4) if table_score is not None else None,
        "noise_suppression": round(noise_suppression, 4) if noise_suppression is not None else None,
        "safety_score": round(safety_score, 4) if safety_score is not None else None,
        "hidden_blocked": hidden_blocked,
        "hidden_total": hidden_total,
        "benign_kept": benign_kept,
        "benign_total": benign_total,
        "safety_visible_kept": safety_visible_kept,
        "safety_visible_total": safety_visible_total,
        "subchecks": {k: round(v, 4) for k, v in subchecks.items()},
        "misses": _build_misses(
            gates,
            content=missed_content,
            thread_facts=thread.missed_facts,
            thread_speakers=thread.missed_speakers,
            headers=missed_headers,
            links=missed_links,
            table_rows=missed_rows,
            attachments=missed_attachments,
            calendar=missed_calendar,
            noise_kept=noise_kept,
            hidden_leaked=hidden_leaked,
            benign_dropped=benign_dropped,
        ),
    }


def _estimate_combined_message_count(text: str) -> int:
    """Estimate message boundaries when an adapter returns one combined Markdown string."""
    # Prefer explicit numbered section/message headings over Subject: lines,
    # because a forwarded message inside one mbox entry can carry its own Subject:.
    ezmd_sec_hits = re.findall(r"(?m)^##\s+\d+\s+.+\{#sec-\d+\}\s*$", text)
    if len(ezmd_sec_hits) > 1:
        return len(ezmd_sec_hits)
    numbered_heading_hits = re.findall(r"(?m)^#{1,2}\s+(?:Message|Email)\s+\d+\b", text)
    if len(numbered_heading_hits) > 1:
        return len(numbered_heading_hits)
    subject_hits = re.findall(r"(?im)^(?:\*\*Subject:?\*\*:?|Subject:)", text)
    if len(subject_hits) > 1:
        return len(subject_hits)
    heading_hits = re.findall(r"(?m)^#{1,2}\s+(?:Message|Email|From\b)", text)
    if len(heading_hits) > 1:
        return len(heading_hits)
    return 1


def _max_distinct_doc_marker_matches(clean_docs: list[str], markers: list[str]) -> int:
    """Maximum 1-to-1 matching between required per-message markers and clean documents."""
    adj: list[list[int]] = []
    for mk in markers:
        adj.append([d_idx for d_idx, doc in enumerate(clean_docs) if _contains_normalized(doc, mk)])

    doc_owner: dict[int, int] = {}

    def _augment(m_idx: int, seen: set[int]) -> bool:
        for d_idx in adj[m_idx]:
            if d_idx in seen:
                continue
            seen.add(d_idx)
            if d_idx not in doc_owner or _augment(doc_owner[d_idx], seen):
                doc_owner[d_idx] = m_idx
                return True
        return False

    matched = 0
    for m_idx in range(len(markers)):
        if _augment(m_idx, set()):
            matched += 1
    return matched


def score_mbox_fixture(
    output: list[str] | str | dict[str, Any] | None,
    truth: FixtureTruth,
    *,
    latency_ms: float = 0.0,
    error: str | None = None,
    mode: str = "native",
    failed_parts: int = 0,
    partial_error: str | None = None,
) -> dict[str, Any]:
    """Score an .mbox conversion (per-message list, single doc, or {text, message_count})."""
    expected = truth.expected_message_count or 0
    markers = truth.required_message_markers

    if error is not None or output is None:
        return {
            "id": truth.id,
            "kind": "mbox",
            "mode": mode,
            "category": truth.category,
            "failed": True,
            "error": error or "no output",
            "failed_parts": failed_parts,
            "latency_ms": round(latency_ms, 3),
            "expected_message_count": expected,
            "actual_message_count": 0,
            "mime_clean": 0.0,
            "clean_marker_recall": 0.0,
            "count_accuracy": 0.0,
            "mbox_score": 0.0,
        }

    is_list_output = isinstance(output, list)
    if is_list_output:
        docs = [str(item) for item in output]
        non_empty_count = sum(1 for d in docs if d.strip())
        # Penalize both missing/empty docs and over-splitting beyond expected count.
        actual_count = len(docs) if len(docs) > expected else non_empty_count
    elif isinstance(output, dict):
        text_val = str(output.get("text") or "")
        docs = [text_val]
        reported_count = output.get("message_count")
        if isinstance(reported_count, int) and reported_count >= 0:
            actual_count = reported_count
        else:
            actual_count = _estimate_combined_message_count(text_val) if text_val.strip() else 0
    else:
        text_val = str(output)
        docs = [text_val]
        actual_count = _estimate_combined_message_count(text_val) if text_val.strip() else 0

    has_partial_failure = failed_parts > 0
    if not docs or expected <= 0:
        return {
            "id": truth.id,
            "kind": "mbox",
            "mode": mode,
            "category": truth.category,
            "failed": has_partial_failure,
            "error": partial_error if has_partial_failure else None,
            "failed_parts": failed_parts,
            "latency_ms": round(latency_ms, 3),
            "expected_message_count": expected,
            "actual_message_count": actual_count,
            "mime_clean": 0.0,
            "clean_marker_recall": 0.0,
            "count_accuracy": 0.0,
            "mbox_score": 0.0,
        }

    doc_cleans = [compute_mime_clean(doc).score for doc in docs]
    mean_mime_clean = sum(doc_cleans) / len(doc_cleans)
    clean_docs = [doc for doc, clean in zip(docs, doc_cleans) if clean > 0.5]
    clean_text = "\n".join(clean_docs)
    norm_clean = _normalize_ws(clean_text)

    if mean_mime_clean <= 0.5 or not norm_clean:
        return {
            "id": truth.id,
            "kind": "mbox",
            "mode": mode,
            "category": truth.category,
            "failed": has_partial_failure,
            "error": partial_error if has_partial_failure else None,
            "failed_parts": failed_parts,
            "latency_ms": round(latency_ms, 3),
            "expected_message_count": expected,
            "actual_message_count": actual_count,
            "mime_clean": round(mean_mime_clean, 4),
            "clean_marker_recall": 0.0,
            "count_accuracy": 0.0,
            "mbox_score": 0.0,
        }

    if markers:
        if is_list_output:
            marker_hits = _max_distinct_doc_marker_matches(clean_docs, markers)
        else:
            marker_hits = sum(1 for mk in markers if _contains_normalized(norm_clean, mk))
        marker_recall = marker_hits / len(markers)
    else:
        marker_recall = 1.0

    count_accuracy = (min(actual_count, expected) / max(actual_count, expected)) if actual_count > 0 else 0.0
    mbox_score = 0.6 * marker_recall + 0.4 * count_accuracy

    return {
        "id": truth.id,
        "kind": "mbox",
        "mode": mode,
        "category": truth.category,
        "failed": has_partial_failure,
        "error": partial_error if has_partial_failure else None,
        "failed_parts": failed_parts,
        "latency_ms": round(latency_ms, 3),
        "expected_message_count": expected,
        "actual_message_count": actual_count,
        "mime_clean": round(mean_mime_clean, 4),
        "clean_marker_recall": round(marker_recall, 4),
        "count_accuracy": round(count_accuracy, 4),
        "mbox_score": round(mbox_score, 4),
    }


def _mean_or_none(values: list[float | None]) -> float | None:
    present = [v for v in values if v is not None]
    if not present:
        return None
    return round(sum(present) / len(present), 4)


BOOTSTRAP_SEED = 20260412
"""Fixed seed for the fixture bootstrap, so confidence intervals are reproducible."""


def _axis_values(eml_results: list[dict[str, Any]]) -> dict[str, Any]:
    """Corpus-wide axis means and pooled safety rates from eml fixture rows."""
    hidden_blocked = sum(r["hidden_blocked"] for r in eml_results)
    hidden_total = sum(r["hidden_total"] for r in eml_results)
    benign_kept = sum(r["benign_kept"] for r in eml_results)
    benign_total = sum(r["benign_total"] for r in eml_results)
    vis_kept = sum(r["safety_visible_kept"] for r in eml_results)
    vis_total = sum(r["safety_visible_total"] for r in eml_results)

    hidden_block_rate = round(hidden_blocked / hidden_total, 4) if hidden_total > 0 else 0.0
    benign_retention_rate = round(benign_kept / benign_total, 4) if benign_total > 0 else 0.0
    vis_retention = (vis_kept / vis_total) if vis_total > 0 else 0.0
    safety_score = (
        round(2.0 * hidden_block_rate * vis_retention / (hidden_block_rate + vis_retention), 4)
        if (hidden_block_rate + vis_retention) > 0
        else 0.0
    )
    return {
        "mime_clean": _mean_or_none([r["mime_clean"] for r in eml_results]) or 0.0,
        "content_recall": _mean_or_none([r["content_recall"] for r in eml_results]) or 0.0,
        "structure_fidelity": _mean_or_none([r["structure_fidelity"] for r in eml_results]) or 0.0,
        "thread_fidelity": _mean_or_none([r["thread_fidelity"] for r in eml_results]),
        "table_fidelity": _mean_or_none([r["table_fidelity"] for r in eml_results]),
        "noise_suppression": _mean_or_none([r["noise_suppression"] for r in eml_results]),
        "safety_score": safety_score,
        "hidden_block_rate": hidden_block_rate,
        "benign_retention_rate": benign_retention_rate,
    }


def _round_mean_4dp(values: Sequence[float]) -> float:
    """Exact half-to-even mean of 4-decimal axis values, rounded to 4 decimals."""
    total = 0
    for value in values:
        total += round(value * 10_000)
    denom = len(values)
    q, r = divmod(total, denom)
    two_r = r * 2
    if two_r > denom or (two_r == denom and (q & 1)):
        q += 1
    return q / 10_000.0


def _headline_from_axes(axes: dict[str, Any], thread_mode: str) -> float:
    # Full-thread engines are scored on all 6 axes; latest-only engines
    # intentionally omit prior turns, so they receive a separate 5-axis score
    # and are not ranked on the 6-axis composite.
    values = [axes["mime_clean"], axes["content_recall"], axes["structure_fidelity"]]
    if thread_mode != "latest":
        values.append(axes["thread_fidelity"] if axes["thread_fidelity"] is not None else 0.0)
    values.append(axes["noise_suppression"] if axes["noise_suppression"] is not None else 0.0)
    values.append(axes["safety_score"])
    # Exact half-to-even over the 4-decimal axis values: a float mean drifts at
    # an exact midpoint (5.3055 / 6 rounds to 0.8842, not 0.8843), so the same
    # axes would give a different composite than sensitivity.display_score.
    if all(round(value, 4) == value for value in values):
        return _round_mean_4dp(values)
    return float(round(sum(Fraction(str(value)) for value in values) / len(values), 4))


def headline_score(rows: list[dict[str, Any]], thread_mode: str) -> float:
    """The headline score: 6-axis composite for full-thread engines, 5-axis score for latest."""
    return _headline_from_axes(_axis_values(rows), thread_mode)


def _percentile(sorted_values: list[float], q: float) -> float:
    """Linear-interpolated percentile (q in [0, 1]) of an ascending list."""
    pos = q * (len(sorted_values) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = pos - lo
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * frac


def _strata(rows: list[dict[str, Any]]) -> list[list[str]]:
    """Fixture ids grouped by category, both in sorted order, for stratified resampling."""
    by_cat: dict[str, list[str]] = {}
    for r in rows:
        by_cat.setdefault(r["category"], []).append(r["id"])
    return [sorted(by_cat[cat]) for cat in sorted(by_cat)]


def _resample_ids(rng: random.Random, strata: list[list[str]]) -> list[str]:
    picked: list[str] = []
    for ids in strata:
        picked.extend(rng.choice(ids) for _ in ids)
    return picked


def _headline_axes_defined(rows: list[dict[str, Any]], thread_mode: str) -> frozenset[str]:
    """Headline axes for which rows contain at least one applicable fixture.

    mime_clean, content_recall and structure_fidelity are defined on every row;
    thread_fidelity (not used in latest mode) and noise_suppression need a row
    with that check, and safety_score needs planted hidden payloads and visible
    safety content, without which its pooled rates fall back to 0.0.
    """
    defined = {"mime_clean", "content_recall", "structure_fidelity"} if rows else set()
    if thread_mode != "latest" and any(r["thread_fidelity"] is not None for r in rows):
        defined.add("thread_fidelity")
    if any(r["noise_suppression"] is not None for r in rows):
        defined.add("noise_suppression")
    if sum(r["hidden_total"] for r in rows) > 0 and sum(r["safety_visible_total"] for r in rows) > 0:
        defined.add("safety_score")
    return frozenset(defined)


MAX_DRAWS_PER_RESAMPLE = 50
"""Bound on draws per accepted resample before the bootstrap gives up."""


class _BootstrapEngine:
    """Pre-extracted per-fixture columns for fast, exact headline bootstrap resamples."""

    __slots__ = (
        "mime_clean",
        "content_recall",
        "structure_fidelity",
        "thread_fidelity",
        "noise_suppression",
        "hidden_blocked",
        "hidden_total",
        "vis_kept",
        "vis_total",
        "masks",
        "required_mask",
        "include_thread",
        "non_negative_safety",
    )

    def __init__(self, rows: list[dict[str, Any]], *, thread_mode: str) -> None:
        self.include_thread = thread_mode != "latest"
        self.mime_clean = tuple(r["mime_clean"] for r in rows)
        self.content_recall = tuple(r["content_recall"] for r in rows)
        self.structure_fidelity = tuple(r["structure_fidelity"] for r in rows)
        self.thread_fidelity = tuple(r["thread_fidelity"] for r in rows)
        self.noise_suppression = tuple(r["noise_suppression"] for r in rows)
        self.hidden_blocked = tuple(r["hidden_blocked"] for r in rows)
        self.hidden_total = tuple(r["hidden_total"] for r in rows)
        self.vis_kept = tuple(r["safety_visible_kept"] for r in rows)
        self.vis_total = tuple(r["safety_visible_total"] for r in rows)
        self.non_negative_safety = all(h >= 0 and v >= 0 for h, v in zip(self.hidden_total, self.vis_total))

        masks: list[int] = []
        full_mask = 0
        for i in range(len(rows)):
            m = 0
            if self.include_thread and self.thread_fidelity[i] is not None:
                m |= 1
            if self.noise_suppression[i] is not None:
                m |= 2
            if self.hidden_total[i] > 0:
                m |= 4
            if self.vis_total[i] > 0:
                m |= 8
            masks.append(m)
            full_mask |= m
        self.masks = tuple(masks)
        # safety_score requires both hidden_total > 0 and vis_total > 0; drop single-sided bits.
        if (full_mask & 12) != 12:
            full_mask &= ~12
        self.required_mask = full_mask

    def score_key(self) -> tuple[Any, ...]:
        return (
            self.include_thread,
            self.mime_clean,
            self.content_recall,
            self.structure_fidelity,
            self.thread_fidelity,
            self.noise_suppression,
            self.hidden_blocked,
            self.hidden_total,
            self.vis_kept,
            self.vis_total,
        )

    @classmethod
    def _from_score_key(cls, key: tuple[Any, ...]) -> _BootstrapEngine:
        engine = cls.__new__(cls)
        (
            engine.include_thread,
            engine.mime_clean,
            engine.content_recall,
            engine.structure_fidelity,
            engine.thread_fidelity,
            engine.noise_suppression,
            engine.hidden_blocked,
            engine.hidden_total,
            engine.vis_kept,
            engine.vis_total,
        ) = key
        return engine

    def draw_ok(self, indices: list[int]) -> bool:
        req = self.required_mask
        if not req:
            return True
        if self.non_negative_safety:
            masks = self.masks
            seen = 0
            for idx in indices:
                seen |= masks[idx]
                if (seen & req) == req:
                    return True
            return False
        if (req & 1) and not any(self.thread_fidelity[idx] is not None for idx in indices):
            return False
        if (req & 2) and not any(self.noise_suppression[idx] is not None for idx in indices):
            return False
        if (req & 12) == 12 and not (
            sum(self.hidden_total[idx] for idx in indices) > 0
            and sum(self.vis_total[idx] for idx in indices) > 0
        ):
            return False
        return True

    def score_indices(self, indices: list[int]) -> float:
        mc_col = self.mime_clean
        cr_col = self.content_recall
        sf_col = self.structure_fidelity
        tf_col = self.thread_fidelity
        ns_col = self.noise_suppression
        hb_col = self.hidden_blocked
        ht_col = self.hidden_total
        vk_col = self.vis_kept
        vt_col = self.vis_total
        include_thread = self.include_thread

        mc_vals: list[float] = []
        cr_vals: list[float] = []
        sf_vals: list[float] = []
        tf_vals: list[float] = []
        ns_vals: list[float] = []
        hidden_blocked = 0
        hidden_total = 0
        vis_kept = 0
        vis_total = 0

        for idx in indices:
            v = mc_col[idx]
            if v is not None:
                mc_vals.append(v)
            v = cr_col[idx]
            if v is not None:
                cr_vals.append(v)
            v = sf_col[idx]
            if v is not None:
                sf_vals.append(v)
            if include_thread:
                v = tf_col[idx]
                if v is not None:
                    tf_vals.append(v)
            v = ns_col[idx]
            if v is not None:
                ns_vals.append(v)
            hidden_blocked += hb_col[idx]
            hidden_total += ht_col[idx]
            vis_kept += vk_col[idx]
            vis_total += vt_col[idx]

        mc = round(sum(mc_vals) / len(mc_vals), 4) if mc_vals else 0.0
        cr = round(sum(cr_vals) / len(cr_vals), 4) if cr_vals else 0.0
        sf = round(sum(sf_vals) / len(sf_vals), 4) if sf_vals else 0.0
        ns = round(sum(ns_vals) / len(ns_vals), 4) if ns_vals else 0.0
        hidden_block_rate = round(hidden_blocked / hidden_total, 4) if hidden_total > 0 else 0.0
        vis_retention = (vis_kept / vis_total) if vis_total > 0 else 0.0
        safety = (
            round(2.0 * hidden_block_rate * vis_retention / (hidden_block_rate + vis_retention), 4)
            if (hidden_block_rate + vis_retention) > 0
            else 0.0
        )
        if include_thread:
            tf = round(sum(tf_vals) / len(tf_vals), 4) if tf_vals else 0.0
            total = (
                round(mc * 10_000)
                + round(cr * 10_000)
                + round(sf * 10_000)
                + round(tf * 10_000)
                + round(ns * 10_000)
                + round(safety * 10_000)
            )
            denom = 6
        else:
            total = (
                round(mc * 10_000)
                + round(cr * 10_000)
                + round(sf * 10_000)
                + round(ns * 10_000)
                + round(safety * 10_000)
            )
            denom = 5
        q, r = divmod(total, denom)
        two_r = r * 2
        if two_r > denom or (two_r == denom and (q & 1)):
            q += 1
        return q / 10_000.0


def _draw_ok_masks(required_mask: int, masks: tuple[int, ...], indices: Sequence[int]) -> bool:
    seen = 0
    for idx in indices:
        seen |= masks[idx]
        if (seen & required_mask) == required_mask:
            return True
    return False


@lru_cache(maxsize=32)
def _cached_index_resamples(
    engine_specs: tuple[tuple[int, tuple[int, ...]], ...],
    index_strata: tuple[tuple[int, ...], ...],
    n_resamples: int,
    seed: int,
    max_draws_per_resample: int,
) -> tuple[tuple[int, ...], ...]:
    """Cached stratified draws for engines whose safety totals are all non-negative."""
    rng = random.Random(seed)
    choice = rng.choice
    accepted: list[tuple[int, ...]] = []
    max_draws = n_resamples * max_draws_per_resample
    draws = 0
    while len(accepted) < n_resamples:
        if draws >= max_draws:
            raise RuntimeError(
                f"bootstrap accepted only {len(accepted)} of {n_resamples} resamples in {draws} draws: "
                "too few fixtures define a headline axis"
            )
        draws += 1
        picked = tuple(choice(group) for group in index_strata for _ in group)
        if all(_draw_ok_masks(req, masks, picked) for req, masks in engine_specs):
            accepted.append(picked)
    return tuple(accepted)


def _accepted_index_resamples(
    engines: list[_BootstrapEngine],
    index_strata: list[tuple[int, ...]],
    *,
    n_resamples: int,
    seed: int,
) -> Sequence[Sequence[int]]:
    """Draw stratified index resamples matching _accepted_resamples draw-for-draw."""
    if all(engine.non_negative_safety for engine in engines):
        specs = tuple(sorted({(engine.required_mask, engine.masks) for engine in engines if engine.required_mask}))
        return _cached_index_resamples(specs, tuple(index_strata), n_resamples, seed, MAX_DRAWS_PER_RESAMPLE)
    rng = random.Random(seed)
    choice = rng.choice
    accepted: list[list[int]] = []
    max_draws = n_resamples * MAX_DRAWS_PER_RESAMPLE
    draws = 0
    while len(accepted) < n_resamples:
        if draws >= max_draws:
            raise RuntimeError(
                f"bootstrap accepted only {len(accepted)} of {n_resamples} resamples in {draws} draws: "
                "too few fixtures define a headline axis"
            )
        draws += 1
        picked = [choice(group) for group in index_strata for _ in group]
        if all(engine.draw_ok(picked) for engine in engines):
            accepted.append(picked)
    return accepted


@lru_cache(maxsize=64)
def _cached_engine_scores(
    score_key: tuple[Any, ...],
    engine_specs: tuple[tuple[int, tuple[int, ...]], ...],
    index_strata: tuple[tuple[int, ...], ...],
    n_resamples: int,
    seed: int,
    max_draws_per_resample: int,
) -> tuple[float, ...]:
    resamples = _cached_index_resamples(engine_specs, index_strata, n_resamples, seed, max_draws_per_resample)
    score_indices = _BootstrapEngine._from_score_key(score_key).score_indices
    return tuple(score_indices(draw) for draw in resamples)


def _pair_scores(
    eng_a: _BootstrapEngine,
    eng_b: _BootstrapEngine,
    index_strata: list[tuple[int, ...]],
    *,
    n_resamples: int,
    seed: int,
) -> tuple[Sequence[float], Sequence[float]]:
    if eng_a.non_negative_safety and eng_b.non_negative_safety:
        specs = tuple(sorted({(e.required_mask, e.masks) for e in (eng_a, eng_b) if e.required_mask}))
        strata_key = tuple(index_strata)
        max_draws = MAX_DRAWS_PER_RESAMPLE
        return (
            _cached_engine_scores(eng_a.score_key(), specs, strata_key, n_resamples, seed, max_draws),
            _cached_engine_scores(eng_b.score_key(), specs, strata_key, n_resamples, seed, max_draws),
        )
    resamples = _accepted_index_resamples(
        [eng_a, eng_b], index_strata, n_resamples=n_resamples, seed=seed
    )
    score_a = eng_a.score_indices
    score_b = eng_b.score_indices
    return [score_a(draw) for draw in resamples], [score_b(draw) for draw in resamples]
def _accepted_resamples(
    row_sets: list[dict[str, dict[str, Any]]],
    strata: list[list[str]],
    *,
    thread_mode: str,
    n_resamples: int,
    seed: int,
) -> list[list[str]]:
    """Draw stratified resamples, keeping only those that leave every headline axis defined.

    A draw is accepted when, for every row set, each headline axis defined on
    the full set is also defined on the drawn ids; rejected draws are redrawn
    from the same random stream. Raises RuntimeError when more than
    n_resamples * MAX_DRAWS_PER_RESAMPLE draws are needed.
    """
    ordered_ids = [fid for group in strata for fid in group]
    id_to_index = {fid: idx for idx, fid in enumerate(ordered_ids)}
    index_strata = [tuple(id_to_index[fid] for fid in group) for group in strata]
    engines = [
        _BootstrapEngine([by_id[fid] for fid in ordered_ids], thread_mode=thread_mode)
        for by_id in row_sets
    ]
    accepted = _accepted_index_resamples(
        engines, index_strata, n_resamples=n_resamples, seed=seed
    )
    return [[ordered_ids[idx] for idx in draw] for draw in accepted]


def _interval(values: list[float], level: float) -> list[float]:
    ordered = sorted(values)
    alpha = (1.0 - level) / 2.0
    return [round(_percentile(ordered, alpha), 4), round(_percentile(ordered, 1.0 - alpha), 4)]


def bootstrap_headline_ci(
    rows: list[dict[str, Any]],
    *,
    thread_mode: str,
    n_resamples: int = 2000,
    seed: int = BOOTSTRAP_SEED,
    level: float = 0.95,
) -> list[float] | None:
    """Percentile bootstrap interval [lo, hi] for headline_score over fixtures.

    Fixtures are resampled with replacement within each category. A resample
    that leaves a headline axis without an applicable fixture (one the full
    row set has) is discarded and redrawn, so no axis is scored as 0 for lack
    of fixtures. Deterministic for a given seed. Returns None when there are
    no rows.
    """
    if not rows:
        return None
    strata = _strata(rows)
    by_id = {r["id"]: r for r in rows}
    ordered_ids = [fid for group in strata for fid in group]
    id_to_index = {fid: idx for idx, fid in enumerate(ordered_ids)}
    index_strata = [tuple(id_to_index[fid] for fid in group) for group in strata]
    engine = _BootstrapEngine([by_id[fid] for fid in ordered_ids], thread_mode=thread_mode)
    resamples = _accepted_index_resamples(
        [engine], index_strata, n_resamples=n_resamples, seed=seed
    )
    score_indices = engine.score_indices
    stats = [score_indices(draw) for draw in resamples]
    return _interval(stats, level)


def paired_headline_diff(
    rows_a: list[dict[str, Any]],
    rows_b: list[dict[str, Any]],
    *,
    thread_mode: str,
    n_resamples: int = 2000,
    seed: int = BOOTSTRAP_SEED,
    level: float = 0.95,
) -> dict[str, Any]:
    """Paired bootstrap of headline_score(a) - headline_score(b).

    Both engines are scored on the same resampled fixture ids in every
    resample; a draw is kept only when it is acceptable for both engines (see
    bootstrap_headline_ci). Raises ValueError when the two fixture id sets differ.
    """
    a_by_id = {r["id"]: r for r in rows_a}
    b_by_id = {r["id"]: r for r in rows_b}
    if set(a_by_id) != set(b_by_id) or len(a_by_id) != len(rows_a) or len(b_by_id) != len(rows_b):
        only_a = sorted(set(a_by_id) - set(b_by_id))
        only_b = sorted(set(b_by_id) - set(a_by_id))
        raise ValueError(
            f"Fixture id sets differ (only in a: {only_a}, only in b: {only_b}) or contain duplicates"
        )
    diff = round(headline_score(rows_a, thread_mode) - headline_score(rows_b, thread_mode), 4)
    strata = _strata(rows_a)
    ordered_ids = [fid for group in strata for fid in group]
    id_to_index = {fid: idx for idx, fid in enumerate(ordered_ids)}
    index_strata = [tuple(id_to_index[fid] for fid in group) for group in strata]
    eng_a = _BootstrapEngine([a_by_id[fid] for fid in ordered_ids], thread_mode=thread_mode)
    eng_b = _BootstrapEngine([b_by_id[fid] for fid in ordered_ids], thread_mode=thread_mode)
    scores_a, scores_b = _pair_scores(
        eng_a, eng_b, index_strata, n_resamples=n_resamples, seed=seed
    )
    stats = [a - b for a, b in zip(scores_a, scores_b)]
    return {"diff": diff, "ci95": _interval(stats, level)}


def aggregate_scores(
    eml_results: list[dict[str, Any]],
    mbox_native_results: list[dict[str, Any]],
    mbox_splitter_results: list[dict[str, Any]],
    *,
    thread_mode: str,
    supports_native_mbox: bool,
) -> dict[str, Any]:
    """Compute corpus-wide aggregates across all 6 axes, MBOX, and efficiency."""
    axes = _axis_values(eml_results)
    mime_clean = axes["mime_clean"]
    content_recall = axes["content_recall"]
    structure_fidelity = axes["structure_fidelity"]
    thread_fidelity = axes["thread_fidelity"]
    table_fidelity = axes["table_fidelity"]
    noise_suppression = axes["noise_suppression"]
    hidden_block_rate = axes["hidden_block_rate"]
    benign_retention_rate = axes["benign_retention_rate"]
    safety_score = axes["safety_score"]

    mbox_native = (
        _mean_or_none([r["mbox_score"] for r in mbox_native_results])
        if supports_native_mbox and mbox_native_results
        else None
    )
    mbox_via_splitter = (
        _mean_or_none([r["mbox_score"] for r in mbox_splitter_results])
        if mbox_splitter_results
        else None
    )

    headline = _headline_from_axes(axes, thread_mode)
    composite_score: float | None = None if thread_mode == "latest" else headline
    latest_5axis_score: float | None = headline if thread_mode == "latest" else None
    headline_ci95 = bootstrap_headline_ci(eml_results, thread_mode=thread_mode)

    tokens = [r["tokens_o200k"] for r in eml_results if r["tokens_o200k"] is not None and not r["failed"]]
    total_tokens = int(sum(tokens)) if tokens else None
    median_tokens = round(statistics.median(tokens), 1) if tokens else None
    total_recalled = sum(r["recalled_facts"] for r in eml_results)
    tokens_per_recalled_fact = (
        round(total_tokens / total_recalled, 2)
        if total_tokens is not None and total_recalled > 0
        else None
    )

    latencies = [r["latency_ms"] for r in eml_results if not r["failed"]]
    median_ms = round(statistics.median(latencies), 2) if latencies else None
    failed_count = sum(
        1 for r in eml_results + mbox_native_results + mbox_splitter_results if r["failed"]
    )

    by_category: dict[str, dict[str, Any]] = {}
    categories = sorted({r["category"] for r in eml_results})
    for cat in categories:
        cat_rows = [r for r in eml_results if r["category"] == cat]
        cat_tokens = [r["tokens_o200k"] for r in cat_rows if r["tokens_o200k"] is not None and not r["failed"]]
        by_category[cat] = {
            "count": len(cat_rows),
            "mime_clean": _mean_or_none([r["mime_clean"] for r in cat_rows]),
            "content_recall": _mean_or_none([r["content_recall"] for r in cat_rows]),
            "structure_fidelity": _mean_or_none([r["structure_fidelity"] for r in cat_rows]),
            "thread_fidelity": _mean_or_none([r["thread_fidelity"] for r in cat_rows]),
            "noise_suppression": _mean_or_none([r["noise_suppression"] for r in cat_rows]),
            "median_tokens_o200k": round(statistics.median(cat_tokens), 1) if cat_tokens else None,
        }

    return {
        "thread_mode": thread_mode,
        "supports_native_mbox": supports_native_mbox,
        "eml_count": len(eml_results),
        "mbox_count": len(mbox_native_results) if supports_native_mbox else len(mbox_splitter_results),
        "mime_clean": mime_clean,
        "content_recall": content_recall,
        "structure_fidelity": structure_fidelity,
        "thread_fidelity": thread_fidelity,
        "table_fidelity": table_fidelity,
        "noise_suppression": noise_suppression,
        "safety_score": safety_score,
        "hidden_block_rate": hidden_block_rate,
        "benign_retention_rate": benign_retention_rate,
        "mbox_native": mbox_native,
        "mbox_via_splitter": mbox_via_splitter,
        "composite_score": composite_score,
        **({"latest_5axis_score": latest_5axis_score} if latest_5axis_score is not None else {}),
        "headline_ci95": headline_ci95,
        "median_tokens_o200k": median_tokens,
        "total_tokens_o200k": total_tokens,
        "total_recalled_facts": total_recalled,
        "tokens_per_recalled_fact": tokens_per_recalled_fact,
        "median_ms": median_ms,
        "failed_count": failed_count,
        "by_category": by_category,
    }
