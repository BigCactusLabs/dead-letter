"""Unicode invisible-text pass: one linear scan over text, tree-aware for HTML.

Removes the invisible code points that carry text a mail client does not
show but a model reading the Markdown does: Tag characters (except the three
RGI subdivision flags), variation selectors outside a sanctioned sequence,
default-ignorable format characters, joiner runs, interlinear annotations and
bidi overrides. Character properties come from the generated Unicode 18.0
tables in ``_unicode_tables``, never from ``unicodedata``; only the check of
a URL host against the browser's IDNA processing uses the ``idna`` package
(see ``_ascii_host``).

A variation selector or an RGI tag tail is kept only directly after its base,
with nothing removed in between. A context-kept character (a joiner, U+200B,
U+034F, U+180E, a Hangul filler, a musical or shorthand format control) is
kept only between its actual neighbours in the output: the last character
the pass kept and the next character it always keeps. At most one is kept
between two other kept characters (the Hangul filler pair U+115F U+1160
counts as one), so a kept one is never next to another, and a second pass
over the output changes nothing.

Security invariant: this module reports counts and reason labels only. It
never records, logs, or returns the text it removed.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Callable
from itertools import accumulate
from typing import Any, Literal, NamedTuple, Protocol
from urllib.parse import quote, unquote

from dead_letter.core import _html_parser
from dead_letter.core import _unicode_tables as _tables

REASON_UNICODE_TAG = "unicode_tag_smuggling"
REASON_UNICODE_VARIATION_SELECTOR = "unicode_variation_selector"
REASON_UNICODE_INVISIBLE_FORMAT = "unicode_invisible_format"
REASON_UNICODE_BIDI_CONTROL = "unicode_bidi_control"

Context = Literal["body", "header"]


class _Stats(Protocol):
    count: int
    reasons: set[str]


# Actions, one per class of code point the pass may change.
_TAG = 0  # U+E0000..U+E007F
_SELECTOR = 1  # Variation_Selector
_FORMAT = 2  # always removed
_ZWSP = 3  # U+200B
_MVS = 4  # U+180E
_CGJ = 5  # U+034F
_FILLER = 6  # Hangul fillers
_MUSIC_CONTROL = 7  # U+1D173..U+1D17A
_SHORTHAND_CONTROL = 8  # U+1BCA0..U+1BCA3
_JOINER = 9  # U+200C, U+200D
_ANNOTATION = 10  # U+FFF9..U+FFFB
_OVERRIDE = 11  # U+202D, U+202E
_BIDI = 12  # U+202A..U+202C, U+2066..U+2069: removed from headers, kept in bodies

_ACTION_RANGES: tuple[tuple[int, tuple[tuple[int, int], ...]], ...] = (
    (_TAG, ((0xE0000, 0xE007F),)),
    (_SELECTOR, _tables.VARIATION_SELECTOR_RANGES),
    (_FORMAT, (
        (0x00AD, 0x00AD), (0x17B4, 0x17B5), (0x2060, 0x2064), (0x206A, 0x206F), (0xFEFF, 0xFEFF),
        *_tables.UNASSIGNED_DEFAULT_IGNORABLE_RANGES,
    )),
    (_ZWSP, ((0x200B, 0x200B),)),
    (_MVS, ((0x180E, 0x180E),)),
    (_CGJ, ((0x034F, 0x034F),)),
    (_FILLER, tuple((point, point) for point in _tables.HANGUL_FILLERS)),
    (_MUSIC_CONTROL, ((0x1D173, 0x1D17A),)),
    (_SHORTHAND_CONTROL, ((0x1BCA0, 0x1BCA3),)),
    (_JOINER, ((0x200C, 0x200D),)),
    (_ANNOTATION, ((0xFFF9, 0xFFFB),)),
    (_OVERRIDE, ((0x202D, 0x202E),)),
    (_BIDI, ((0x202A, 0x202C), (0x2066, 0x2069))),
)
_ACTIONS: dict[str, int] = {
    chr(point): action
    for action, ranges in _ACTION_RANGES
    for first, last in ranges
    for point in range(first, last + 1)
}
_REASONS = {
    _TAG: REASON_UNICODE_TAG,
    _SELECTOR: REASON_UNICODE_VARIATION_SELECTOR,
    _OVERRIDE: REASON_UNICODE_BIDI_CONTROL,
    _BIDI: REASON_UNICODE_BIDI_CONTROL,
}
# Bodies keep an override's direction as an embedding, so it cannot reorder
# text. The replacement happens before the scan: an override is always kept
# (as its embedding), so context rules see it as kept text.
_OVERRIDE_EMBEDDINGS = str.maketrans({"\u202d": "\u202a", "\u202e": "\u202b"})
_OVERRIDE_RUN_RE = re.compile("[\u202d\u202e]+")


def _char_class(actions: set[int]) -> str:
    parts = []
    for action, ranges in _ACTION_RANGES:
        if action in actions:
            for first, last in ranges:
                parts.append(f"\\U{first:08x}" if first == last else f"\\U{first:08x}-\\U{last:08x}")
    return "".join(parts)


_HEADER_CLASS = _char_class(set(range(_BIDI + 1)))
_BODY_CLASS = _char_class(set(range(_BIDI)) - {_OVERRIDE})
# Runs of code points the scan may remove, and single code points it always
# keeps. Body overrides are replaced before the scan, so they are kept text.
_HEADER_RUN_RE = re.compile(f"[{_HEADER_CLASS}]+")
_BODY_RUN_RE = re.compile(f"[{_BODY_CLASS}]+")
_HEADER_PLAIN_RE = re.compile(f"[^{_HEADER_CLASS}]")
_BODY_PLAIN_RE = re.compile(f"[^{_BODY_CLASS}]")
# Any code point the body rules change, overrides included.
_BODY_ANY_RE = re.compile(f"[{_char_class(set(range(_BIDI)))}]")
_TAG_RUN_RE = re.compile("[\U000e0000-\U000e007f]+")
# Delimiters and the line breaks (str.splitlines) an annotation may not cross.
_ANNOTATION_SCAN_RE = re.compile("[\ufff9-\ufffb\n\r\x0b\x0c\x1c-\x1e\x85\u2028\u2029]")
_ANNOTATION_DELIMITERS = frozenset("\ufff9\ufffa\ufffb")
# Raw HTML that may hold an annotation delimiter, as a character or a
# numeric character reference (none of the three has a named reference).
_HTML_ANNOTATION_RE = re.compile(r"[\ufff9-\ufffb]|&#(?:[xX]0*[fF]{3}[9aAbB]|0*6552[789])")
# 7-bit/8-bit ANSI escape sequences (CSI, OSC, DCS/APC/PM/SOS, 2-byte ESC)
# and dangerous C0/DEL/C1 control characters. Possessive quantifiers and
# excluding all string-sequence starters (\x1b\x90\x98\x9d\x9e\x9f) from
# negated payload classes keep matching strictly O(N) on unterminated runs.
# Preserves \t (\x09), \n (\x0a), \r (\x0d), \x85 (NEL), and \x0b/\x0c/\x1c
# (line-separator handling pinned in tests/core/test_render.py).
_ANSI_CONTROL_RE = re.compile(
    r"(?:"
    r"\x1b\[[0-?]*+[ -/]*+[@-~]"
    r"|\x1b\][^\x07\x1b\x90\x98\x9c\x9d\x9e\x9f]*+(?:\x07|\x1b\\|\x9c)"
    r"|\x1b[PX^_][^\x1b\x90\x98\x9c\x9d\x9e\x9f]*+(?:\x1b\\|\x9c)"
    r"|\x1b[@-Z\\-_]"
    r"|\x9b[0-?]*+[ -/]*+[@-~]"
    r"|\x9d[^\x07\x1b\x90\x98\x9c\x9d\x9e\x9f]*+(?:\x07|\x9c|\x1b\\)"
    r"|[\x90\x98\x9e\x9f][^\x1b\x90\x98\x9c\x9d\x9e\x9f]*+(?:\x9c|\x1b\\)"
    r"|[\x00-\x08\x0e-\x1a\x1b\x1d-\x1f\x7f\x80-\x84\x86-\x9f]"
    r")+"
)
# Fast single-character-class pre-check covering every starter byte of
# _ANSI_CONTROL_RE (avoids running the 7-branch alternation on clean text).
_ANSI_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0e-\x1b\x1d-\x1f\x7f-\x84\x86-\x9f]")
# Numeric character references that lexbor decodes into stripped C0/DEL/C1 bytes.
_HTML_ANSI_CANDIDATE_RE = re.compile(
    r"&#(?:0*(?:[0-8]|1[4-9]|2[0-9]|3[01]|12[7-9]|13[0-2]|13[4-9]|1[45][0-9])"
    r"|[xX]0*(?:[0-8]|[eEfF]|1[0-9a-fA-F]|7[fF]|8[0-46-9a-fA-F]|9[0-9a-fA-F]));"
)
# What a split delimiter becomes before sanitization: a character the pass
# always removes, with the same reason, so the count and the adjacency rules
# see a removed character where the delimiter was.
_SPLIT_DELIMITER = "\u2063"

# Property flags from the generated tables, looked up by bisection and cached.
_STARTS = _tables.PROPERTY_STARTS
_FLAGS = _tables.PROPERTY_FLAGS
_LETTER_OR_MARK = _tables.LETTER_OR_MARK
_JOINABLE = _tables.LETTER_OR_MARK | _tables.EMOJI
_SOUTHEAST_ASIAN = _tables.SOUTHEAST_ASIAN
_MONGOLIAN_LETTER = _tables.MONGOLIAN_LETTER
_HANGUL = _tables.HANGUL
_MUSICAL_SYMBOL = _tables.MUSICAL_SYMBOL
_DUPLOYAN = _tables.DUPLOYAN
_VIRAMA = _tables.VIRAMA
_DUAL_JOINING = _tables.DUAL_JOINING
_MAX_FLAG_CACHE = 1 << 16
_flag_cache: dict[str, int] = {"": 0}


def _flags(char: str) -> int:
    """Property flags of one character; 0 for ``""`` (start or end of text)."""
    value = _flag_cache.get(char)
    if value is None:
        value = _FLAGS[bisect_right(_STARTS, ord(char)) - 1]
        if len(_flag_cache) < _MAX_FLAG_CACHE:
            _flag_cache[char] = value
    return value


# Sanctioned variation sequences: selector -> (base -> selector mask, bit).
_EMOJI_MASKS = dict.fromkeys(_tables.EMOJI_VARIATION_BASES, 0b11)  # bit 0 U+FE0E, bit 1 U+FE0F
_IVD_MASKS = dict(zip(accumulate(_tables.IVD_BASE_DELTAS), _tables.IVD_MASKS))
_SELECTOR_RULES: dict[str, tuple[dict[int, int], int]] = {
    **{chr(0xFE00 + bit): (_tables.STANDARDIZED_VARIANTS, bit) for bit in range(14)},
    "\ufe0e": (_EMOJI_MASKS, 0),
    "\ufe0f": (_EMOJI_MASKS, 1),
    **{chr(point): (_tables.STANDARDIZED_VARIANTS, 16 + index)
       for index, point in enumerate((0x180B, 0x180C, 0x180D, 0x180F))},
    **{chr(0xE0100 + bit): (_IVD_MASKS, bit) for bit in range(0xE01EF - 0xE0100 + 1)},
}


def _tag_tails() -> dict[str, tuple[str, ...]]:
    """RGI tag sequences: base -> the tag runs that complete a sequence after it."""
    tails: dict[str, tuple[str, ...]] = {}
    for sequence in _tables.RGI_EMOJI_TAG_SEQUENCES:
        tails[sequence[0]] = (*tails.get(sequence[0], ()), sequence[1:])
    return tails


_TAG_TAILS = _tag_tails()

# A joiner is kept alone between two letters, marks or emoji: every other
# joiner of a run, mixed or not, is removed (decision of the #389 plan).
# A single joiner that is not part of a run is also kept directly after a
# virama (ZWJ or ZWNJ: Malayalam chillu, Devanagari eyelash ra, half forms)
# or a dual-joining letter (ZWJ only: a forced joining form, as in Arabic
# abbreviations), whatever follows it, because it ends a word there.
_JOINER_SEQUENCES = frozenset({"\u200d", "\u200c"})

# The one filler pair of a conjoining syllable, kept as one unit: choseong
# filler, jungseong filler.
_HANGUL_FILLER_PAIR = "\u115f\u1160"


def _between(flag: int) -> Callable[[str, str], int]:
    return lambda before, after: _flags(before) & flag and _flags(after) & flag


def _next_to(flag: int) -> Callable[[str, str], int]:
    return lambda before, after: _flags(before) & flag or _flags(after) & flag


_JOINER_BETWEEN = _between(_JOINABLE)


def _ends_after(joiner: str, before: str) -> int:
    """Whether a single ``joiner`` directly after ``before`` is kept whatever follows."""
    return _flags(before) & (_VIRAMA if joiner == "\u200c" else _VIRAMA | _DUAL_JOINING)


# Context-kept characters: action -> rule over (last kept, next kept).
_CONTEXT_RULES: dict[int, Callable[[str, str], int]] = {
    # What a kept joiner's neighbours satisfy; the scan also requires that one
    # kept for its left neighbour alone directly follows it, outside a run.
    _JOINER: lambda before, after: _flags(before) & (_VIRAMA | _DUAL_JOINING) or _JOINER_BETWEEN(before, after),
    _ZWSP: _between(_SOUTHEAST_ASIAN),
    _CGJ: _between(_LETTER_OR_MARK),
    _MVS: lambda _before, after: _flags(after) & _MONGOLIAN_LETTER,
    _FILLER: _next_to(_HANGUL),
    _MUSIC_CONTROL: _next_to(_MUSICAL_SYMBOL),
    _SHORTHAND_CONTROL: _next_to(_DUPLOYAN),
}

_IDENTIFIER_HEADERS = frozenset({"message-id", "in-reply-to", "references", "resent-message-id", "content-id"})
_URL_ATTRIBUTES = frozenset({"href", "src"})
# WHATWG special schemes other than file: any run of slashes and backslashes
# after the scheme leads to the authority, so ``https:///host`` names ``host``.
_SPECIAL_SCHEMES = frozenset({"http", "https", "ws", "wss", "ftp"})
_SCHEME_RE = re.compile(r"[\x00-\x20]*(?:([A-Za-z][A-Za-z0-9+.\-]*):)?")
_SLASHES = "/\\"
# WHATWG forbidden domain code points, checked on the ASCII host.
_FORBIDDEN_DOMAIN_RE = re.compile(r"[\x00-\x20#%/:<>?@\[\\\]^|\x7f]")
# Context does not cross these: block boundaries and replaced (non-text) content.
_CONTEXT_BREAK_TAGS = frozenset({
    "address", "article", "aside", "blockquote", "br", "caption", "dd", "details", "dialog",
    "div", "dl", "dt", "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3",
    "h4", "h5", "h6", "header", "hr", "img", "li", "main", "nav", "ol", "p", "pre", "section",
    "summary", "table", "tbody", "td", "tfoot", "th", "thead", "tr", "ul",
})


def _record(stats: _Stats | None, counts: dict[str, int]) -> None:
    if stats is not None and counts:
        stats.count += sum(counts.values())
        stats.reasons.update(counts)


def _annotation_groups(text: str) -> list[tuple[int, int, int]]:
    """Complete ``U+FFF9 annotated U+FFFA annotation U+FFFB`` groups on one line.

    Returns (anchor, separator, terminator) indices. A delimiter out of order
    (a second U+FFF9 or U+FFFA, or a U+FFFA without an anchor) makes its
    group malformed until the U+FFFB that closes it, so no text of it is
    dropped; a line break ends any group.
    """
    groups: list[tuple[int, int, int]] = []
    state = 0  # 0 none, 1 anchored, 2 separated, 3 malformed until its terminator
    anchor = separator = -1
    for match in _ANNOTATION_SCAN_RE.finditer(text):
        char = match.group()
        if char == "\ufff9":
            if state == 0:
                state, anchor = 1, match.start()
            else:
                state = 3
        elif char == "\ufffa":
            if state == 1:
                state, separator = 2, match.start()
            else:
                state = 3
        elif char == "\ufffb":
            if state == 2:
                groups.append((anchor, separator, match.start()))
            state = 0
        else:
            state = 0
    return groups


def _annotation_spans(text: str, offset: int = 0, spans: dict[int, int] | None = None) -> dict[int, int]:
    """Map each complete group's U+FFFA index to the index after its U+FFFB.

    The span is the annotation text the pass drops with its delimiters.
    """
    spans = {} if spans is None else spans
    if "\ufffa" in text:
        for _anchor, separator, terminator in _annotation_groups(text):
            spans[offset + separator] = offset + terminator + 1
    return spans


def _scan(
    text: str,
    header: bool,
    spans: dict[int, int] | None,
    counts: dict[str, int],
    strict: bool = False,
    drop_tags: bool = False,
) -> tuple[str, list[int]]:
    """Clean one text; returns it and the intervals it keeps.

    The text is returned with body overrides already replaced by embeddings
    (same length); the intervals are a flat ``[start, stop, ...]`` list in
    order. ``spans`` (see ``_annotation_spans``) is the annotation text to
    drop. One removal is counted per contiguous run of one reason.

    One forward pass: the regex jumps over text the pass always keeps, and
    the next always-kept character is found by a cursor that only moves
    forward, so the work is linear in the length of the text.

    ``strict`` (URL components): a context-kept character is kept only when
    no percent-encoded removal sits on either side of it in the output, so a
    percent-encoded neighbour never changes its context. When ``drop_tags`` is
    true, removed Tag characters are dropped rather than percent-encoded and
    therefore do not separate a joiner from its neighbours.
    """
    if not header and ("\u202d" in text or "\u202e" in text):
        text, runs = _OVERRIDE_RUN_RE.subn(lambda run: run.group().translate(_OVERRIDE_EMBEDDINGS), text)
        counts[REASON_UNICODE_BIDI_CONTROL] = counts.get(REASON_UNICODE_BIDI_CONTROL, 0) + runs
    length = len(text)
    run_re = _HEADER_RUN_RE if header else _BODY_RUN_RE
    match = run_re.search(text)
    if match is None:
        return text, [0, length] if length else []
    plain_search = (_HEADER_PLAIN_RE if header else _BODY_PLAIN_RE).search
    span_list = sorted(spans.items()) if spans else []
    span_count = len(span_list)
    span_index = 0  # first span that may still contain a lookahead result
    found = -1  # the next always-kept index found by the last lookahead

    def lookahead(position: int) -> str:
        """The first always-kept character at or after ``position``; "" if none."""
        nonlocal found, span_index
        if found < position:
            while True:
                plain = plain_search(text, position)
                found = length if plain is None else plain.start()
                while span_index < span_count and span_list[span_index][1] <= found:
                    span_index += 1
                if span_index < span_count and span_list[span_index][0] < found:
                    position = span_list[span_index][1]  # inside dropped annotation text
                    continue
                break
        return text[found] if found < length else ""

    kept: list[int] = []
    last = ""  # the last character kept
    adjacent = True  # the character just before the cursor was kept
    encoded_before = False  # a removed char that will be percent-encoded sits between ``last`` and cursor
    gap = False  # a context-kept character was kept since the last other kept character
    previous: str | None = None  # reason of the removal just before the cursor
    position = 0
    while match is not None:
        start, end = match.span()
        if start > position:
            if kept and kept[-1] == position:
                kept[-1] = start
            else:
                kept += (position, start)
            last = text[start - 1]
            adjacent = True
            encoded_before = False
            gap = False
            previous = None
        index = start
        while index < end:
            char = text[index]
            action = _ACTIONS[char]
            stop = 0  # end of what is kept from ``index``; 0 if removed
            if action == _SELECTOR:
                if adjacent and last:
                    masks, bit = _SELECTOR_RULES[char]
                    mask = masks.get(ord(last))
                    if mask is not None and mask >> bit & 1:
                        stop = index + 1
            elif action == _TAG:
                if adjacent:
                    for tail in _TAG_TAILS.get(last, ()):
                        if text.startswith(tail, index):
                            stop = index + len(tail)
                            break
            elif action in _CONTEXT_RULES:
                if not gap:
                    after = index + 2 if text.startswith(_HANGUL_FILLER_PAIR, index) else index + 1
                    strict_ok = True
                    if strict:
                        if encoded_before:
                            strict_ok = False
                        else:
                            probe = after
                            if drop_tags:
                                while probe < length and _ACTIONS.get(text[probe]) == _TAG:
                                    probe += 1
                            strict_ok = probe == length or text[probe] not in _ACTIONS
                    if strict_ok:
                        if action == _JOINER:
                            keep = (
                                adjacent
                                and _ends_after(char, last)
                                and text[after:after + 1] not in _JOINER_SEQUENCES
                            ) or _JOINER_BETWEEN(last, lookahead(after))
                        else:
                            keep = _CONTEXT_RULES[action](last, lookahead(after))
                        if keep:
                            stop = after
            if stop:
                if kept and kept[-1] == index:
                    kept[-1] = stop
                else:
                    kept += (index, stop)
                last = text[stop - 1]
                adjacent = True
                encoded_before = False
                gap = action in _CONTEXT_RULES
                previous = None
                index = stop
                continue
            reason = _REASONS.get(action, REASON_UNICODE_INVISIBLE_FORMAT)
            if previous != reason:
                counts[reason] = counts.get(reason, 0) + 1
                previous = reason
            adjacent = False
            if not (drop_tags and action == _TAG):
                encoded_before = True
            if action == _ANNOTATION and spans and index in spans:
                # Drop the annotation text; it may end inside this run or
                # after it, never before the cursor.
                index = spans[index]
                if index > end:
                    break
                continue
            index += 1
        position = index
        match = run_re.search(text, position) if position < length else None
    if position < length:
        if kept and kept[-1] == position:
            kept[-1] = length
        else:
            kept += (position, length)
    return text, kept


def _join(text: str, kept: list[int]) -> str:
    if len(kept) == 2 and kept[0] == 0 and kept[1] == len(text):
        return text
    return "".join(text[kept[index]:kept[index + 1]] for index in range(0, len(kept), 2))


def _strip_ansi_controls(text: str, counts: dict[str, int]) -> str:
    """Remove ANSI escape sequences and dangerous C0/DEL/C1 control characters."""
    if _ANSI_CONTROL_CHAR_RE.search(text) is None:
        return text
    cleaned, removed = _ANSI_CONTROL_RE.subn("", text)
    if removed:
        counts[REASON_UNICODE_INVISIBLE_FORMAT] = counts.get(REASON_UNICODE_INVISIBLE_FORMAT, 0) + removed
    return cleaned


def _clean(text: str, header: bool, drop_annotations: bool, counts: dict[str, int]) -> str:
    text = _strip_ansi_controls(text, counts)
    spans = _annotation_spans(text) if drop_annotations else None
    return _join(*_scan(text, header, spans, counts))


def has_invisible_candidates(text: str) -> bool:
    """Fast pre-check: whether ``text`` contains any code point the Unicode pass inspects."""
    if not text:
        return False
    if text.isascii():
        return _ANSI_CONTROL_CHAR_RE.search(text) is not None
    return _HEADER_RUN_RE.search(text) is not None or _ANSI_CONTROL_CHAR_RE.search(text) is not None


def clean_text(text: str, stats: _Stats | None = None, *, context: Context = "body") -> str:
    """Run the pass over one text (a plain-text body, a header value, a subject).

    Header context removes every explicit bidi control; body context turns
    overrides into embeddings and keeps the rest. Returns ``text`` itself
    when nothing changed.
    """
    if not text:
        return text
    header = context == "header"
    has_ansi = _ANSI_CONTROL_CHAR_RE.search(text) is not None
    has_unicode = (
        False
        if text.isascii()
        else (_HEADER_RUN_RE if header else _BODY_ANY_RE).search(text) is not None
    )
    if not has_ansi and not has_unicode:
        return text
    counts: dict[str, int] = {}
    cleaned = _strip_ansi_controls(text, counts) if has_ansi else text
    if has_unicode:
        spans = _annotation_spans(cleaned)
        cleaned = _join(*_scan(cleaned, header, spans, counts))
    _record(stats, counts)
    return cleaned if cleaned != text else text


def clean_identifier(value: str, stats: _Stats | None = None) -> str:
    """Clean a message or content identifier (Message-ID, References, Content-ID, ``cid:``).

    Header rules, but annotation text is never dropped, so an identifier
    loses only invisible code points. Every ``<...>`` token is bounded by
    characters the pass always keeps, so a token cleans the same alone as
    inside a list: a reply's ``References`` still pairs with its parent's
    ``Message-ID``, and a ``cid:`` reference with its part's Content-ID.
    """
    if not value or (
        _ANSI_CONTROL_CHAR_RE.search(value) is None
        and (value.isascii() or _HEADER_RUN_RE.search(value) is None)
    ):
        return value
    counts: dict[str, int] = {}
    cleaned = _clean(value, True, False, counts)
    _record(stats, counts)
    return cleaned


def clean_reference(value: str, stats: _Stats | None = None) -> str:
    """Clean a reference reported in diagnostics (a removed image's ``src``).

    Removes what the pass removes and never percent-encodes it, unlike
    ``clean_url``: a diagnostic never carries the removed characters in a
    recoverable form. URL domain hosts follow host-stripping rules (removing
    every candidate character such as U+034F), while ``cid:`` values clean as
    their Content-ID does.
    """
    if not value or (
        _ANSI_CONTROL_CHAR_RE.search(value) is None
        and (value.isascii() or _HEADER_RUN_RE.search(value) is None)
    ):
        return value
    work = _whatwg_preprocess(value)
    parts = _url_parts(work)
    if parts.domain_host and parts.host_start >= 0:
        counts: dict[str, int] = {}
        host_raw = work[parts.host_start:parts.host_end]
        host_cleaned = _clean_host(host_raw, counts)
        if host_cleaned is None:
            host_cleaned = _HEADER_RUN_RE.sub("", host_raw)
        cleaned = (
            _clean(work[:parts.host_start], True, False, counts)
            + host_cleaned
            + _clean(work[parts.host_end:], True, False, counts)
        )
        _record(stats, counts)
        return cleaned
    return clean_identifier(value, stats)


def clean_header_value(name: str, value: str, stats: _Stats | None = None) -> str:
    """Clean one header value, choosing identifier rules for threading keys."""
    if name.lower() in _IDENTIFIER_HEADERS:
        return clean_identifier(value, stats)
    return clean_text(value, stats, context="header")


def clean_headers(headers: dict[str, Any], stats: _Stats | None = None) -> dict[str, Any]:
    """Clean header values (strings, and strings inside lists); keys are unchanged."""
    cleaned: dict[str, Any] = {}
    for name, value in headers.items():
        if isinstance(value, str):
            value = clean_header_value(str(name), value, stats)
        elif isinstance(value, list):
            value = [clean_header_value(str(name), item, stats) if isinstance(item, str) else item for item in value]
        cleaned[name] = value
    return cleaned


# --- URLs -------------------------------------------------------------------


_WHATWG_C0_SPACE = "".join(chr(cp) for cp in range(0x21))
_WHATWG_TAB_NL_RE = re.compile(r"[\t\n\r]+")


def _whatwg_preprocess(value: str) -> str:
    """WHATWG URL preprocessing: trim leading/trailing C0+space and strip ASCII tab/newline."""
    return _WHATWG_TAB_NL_RE.sub("", value.strip(_WHATWG_C0_SPACE))


class _UrlParts(NamedTuple):
    scheme: str | None  # lower case
    authority: bool  # the URL has an authority
    host_start: int  # -1 when there is no authority
    host_end: int
    domain_host: bool  # True for special/file/scheme-relative domain hosts; False for opaque authorities


def _url_parts(value: str) -> _UrlParts:
    """Where the scheme, authority and host of ``value`` are (WHATWG, no base URL).

    Special schemes (``http``, ``https``, ``ws``, ``wss``, ``ftp``) reach
    the authority past any run of slashes and backslashes; ``file`` and a
    scheme-relative reference (read against a special base) past two; any
    other scheme past ``//``, with an opaque host that is not a domain.
    """
    scheme_match = _SCHEME_RE.match(value)
    assert scheme_match is not None  # the pattern matches the empty string
    scheme = scheme_match.group(1)
    scheme = scheme.lower() if scheme is not None else None
    position = scheme_match.end()
    length = len(value)
    special = scheme is None or scheme in _SPECIAL_SCHEMES or scheme == "file"
    if scheme in _SPECIAL_SCHEMES:
        authority_start = position
        while authority_start < length and value[authority_start] in _SLASHES:
            authority_start += 1
    elif special and position + 1 < length and value[position] in _SLASHES and value[position + 1] in _SLASHES:
        authority_start = position + 2
        if scheme is None:
            while authority_start < length and value[authority_start] in _SLASHES:
                authority_start += 1
    elif not special and value.startswith("//", position):
        authority_start = position + 2
        authority_end = length
        for delimiter in "/?#":
            found = value.find(delimiter, authority_start, authority_end)
            if found != -1:
                authority_end = found
        return _UrlParts(scheme, True, authority_start, authority_end, False)
    else:
        return _UrlParts(scheme, False, -1, -1, False)
    authority_end = length
    for delimiter in "/?#\\":
        found = value.find(delimiter, authority_start, authority_end)
        if found != -1:
            authority_end = found
    host_start = value.rfind("@", authority_start, authority_end) + 1 or authority_start
    if value.startswith("[", host_start):
        bracket = value.find("]", host_start, authority_end)
        host_end = authority_end if bracket == -1 else bracket + 1
    else:
        colon = value.find(":", host_start, authority_end)
        host_end = authority_end if colon == -1 else colon
    return _UrlParts(scheme, True, host_start, host_end, True)


def _ascii_host(host: str) -> str | None:
    """The ASCII form a browser gives ``host`` (WHATWG domain to ASCII), or None if invalid.

    UTS #46 nontransitional processing without STD3 rules or DNS length
    checks, with CheckJoiners and CheckBidi, as the URL standard runs it.
    The mapping table comes from the ``idna`` package; without it every host
    counts as invalid, so its link is dropped rather than guessed at.
    """
    if host.startswith("["):
        return None  # an IPv6 literal with an invisible character does not parse
    try:
        import idna
        from idna.core import check_bidi, check_initial_combiner, valid_contextj
    except ImportError:  # pragma: no cover - idna ships with the MCP dependency
        return None
    import unicodedata  # bidi classes, as idna's own Bidi Rule reads them

    domain = unquote(host, errors="replace")
    try:
        mapped = idna.uts46_remap(domain, std3_rules=False)
        ascii_labels: list[str] = []
        unicode_labels: list[str] = []
        for label in mapped.split("."):
            if label.startswith("xn--"):
                # Punycode as written: valid only if it decodes to a valid,
                # non-ASCII label that does not itself start with "xn--".
                if not label.isascii():
                    return None
                decoded = label[4:].encode("ascii").decode("punycode")
                if (
                    not decoded
                    or decoded.isascii()
                    or decoded.startswith("xn--")
                    or idna.uts46_remap(decoded, std3_rules=False) != decoded
                ):
                    return None
                unicode_label, ascii_label = decoded, label
            elif label.isascii():
                unicode_label = ascii_label = label
            else:
                unicode_label, ascii_label = label, "xn--" + label.encode("punycode").decode("ascii")
            if not unicode_label.isascii():
                check_initial_combiner(unicode_label)
                for position, char in enumerate(unicode_label):
                    if char in "\u200c\u200d" and not valid_contextj(unicode_label, position):
                        return None
            ascii_labels.append(ascii_label)
            unicode_labels.append(unicode_label)
        if any(
            not label.isascii() and any(unicodedata.bidirectional(char) in ("R", "AL", "AN") for char in label)
            for label in unicode_labels
        ):
            for label in unicode_labels:
                if label:
                    check_bidi(label, check_ltr=True)
    except (idna.IDNAError, UnicodeError, ValueError):
        return None
    result = ".".join(ascii_labels)
    if not result or _FORBIDDEN_DOMAIN_RE.search(result):
        return None
    return result


def _count_removed(text: str, counts: dict[str, int]) -> None:
    """Count every candidate run of ``text`` as removed, one per reason run."""
    for match in _HEADER_RUN_RE.finditer(text):
        previous = None
        for char in match.group():
            reason = _REASONS.get(_ACTIONS[char], REASON_UNICODE_INVISIBLE_FORMAT)
            if reason != previous:
                counts[reason] = counts.get(reason, 0) + 1
                previous = reason


def _clean_host(host: str, counts: dict[str, int]) -> str | None:
    """A host without invisible characters that reaches the same domain, or None.

    Every candidate is removed when the browser's ASCII form of the host
    stays the same (UTS #46 ignores most of them). When it changes, because
    a joiner valid under CONTEXTJ is part of the name, the original ASCII
    (``xn--``) form is used. A host the browser rejects gives None: the link
    is dropped rather than pointed at a domain it never named.
    """
    if _HEADER_RUN_RE.search(host) is None:
        return host
    _count_removed(host, counts)
    original = _ascii_host(host)
    if original is None:
        return None
    stripped = _HEADER_RUN_RE.sub("", host)
    return stripped if _ascii_host(stripped) == original else original


def _encode_url_part(text: str, counts: dict[str, int], drop_tags: bool) -> str:
    """Percent-encode (UTF-8) what the pass removes from ``text``; keep the rest.

    Sanctioned sequences stay as written. Removed Tag characters are
    dropped when ``drop_tags``, otherwise encoded too.
    """
    if not text or _HEADER_RUN_RE.search(text) is None:
        return text
    text, kept = _scan(text, True, None, counts, strict=True, drop_tags=drop_tags)
    bounds = [*kept, len(text), len(text)]
    out: list[str] = []
    position = 0
    for index in range(0, len(bounds), 2):
        start, stop = bounds[index], bounds[index + 1]
        if start > position:
            removed = text[position:start]
            if drop_tags:
                removed = _TAG_RUN_RE.sub("", removed)
            out.append(quote(removed, safe=""))
        out.append(text[start:stop])
        position = stop
    return "".join(out)


def _rewrite_url(value: str, parts: _UrlParts, counts: dict[str, int], drop_tags: bool) -> str | None:
    if parts.host_start < 0:
        return _encode_url_part(value, counts, drop_tags)
    if not parts.domain_host:
        # Non-special scheme with an opaque authority (e.g. mailto://host/...):
        # WHATWG percent-encodes invisible characters in opaque hosts rather
        # than dropping them, so never delete tags inside the opaque authority.
        return (
            _encode_url_part(value[:parts.host_start], counts, drop_tags)
            + _encode_url_part(value[parts.host_start:parts.host_end], counts, False)
            + _encode_url_part(value[parts.host_end:], counts, drop_tags)
        )
    host = _clean_host(value[parts.host_start:parts.host_end], counts)
    if host is None:
        _count_removed(value[:parts.host_start], counts)
        _count_removed(value[parts.host_end:], counts)
        return None
    return (
        _encode_url_part(value[:parts.host_start], counts, drop_tags)
        + host
        + _encode_url_part(value[parts.host_end:], counts, drop_tags)
    )


def clean_url(value: str, stats: _Stats | None = None) -> str:
    """Clean an ``href`` or ``src`` value without changing where it leads.

    ``cid:`` references get identifier rules, as the Content-ID they name.
    A domain host loses every candidate code point, or becomes its ASCII
    (``xn--``) form when a joiner is part of the name (see ``_clean_host``);
    outside the host, what the pass removes is percent-encoded and what it
    keeps (a sanctioned selector, an RGI flag, a joiner) stays as written.
    Tag characters are removed unless removing them would make the value
    parse with a different scheme or authority; then they are encoded.
    Returns "" when the host is not one a browser would accept: the link is
    dropped, never redirected.
    """
    if not value or _HEADER_RUN_RE.search(value) is None:
        return value
    counts: dict[str, int] = {}
    cleaned = _clean_url(value, counts)
    _record(stats, counts)
    return "" if cleaned is None else cleaned


def _clean_url(value: str, counts: dict[str, int]) -> str | None:
    work = _whatwg_preprocess(value)
    parts = _url_parts(work)
    if parts.scheme == "cid":
        prefix = work.index(":") + 1
        return work[:prefix] + _clean(work[prefix:], True, False, counts)
    trial: dict[str, int] = {}
    cleaned = _rewrite_url(work, parts, trial, True)
    if cleaned is not None and cleaned != work and _url_parts(cleaned)[:2] != parts[:2]:
        # Removing Tag characters joined text into a scheme or an authority
        # the value did not have; encode them instead, which keeps its parse.
        trial = {}
        cleaned = _rewrite_url(work, parts, trial, False)
    for reason, count in trial.items():
        counts[reason] = counts.get(reason, 0) + count
    return cleaned


# --- HTML -------------------------------------------------------------------


def isolate_annotation_groups(html: str) -> str:
    """Before sanitization, keep each annotation group inside its source text node.

    Sanitization can remove a tag between two text nodes and merge them, so
    a group whose delimiters sat in different nodes would look complete to
    the pass and drop text across a source tag. Every delimiter that is not
    part of a complete group within its own text node becomes U+2063, which
    the pass removes with the same reason. Returns ``html`` itself when no
    delimiter needs it.
    """
    if not html or _HTML_ANNOTATION_RE.search(html) is None:
        return html
    tree = _html_parser.parse_html(html)
    if tree.root is None:
        return html
    nodes = [node for node in tree.root.traverse(include_text=True) if node.tag == "-text"]
    changed = False
    for node in nodes:
        text = node.text_content or ""
        if not any(char in text for char in _ANNOTATION_DELIMITERS):
            continue
        complete = {index for group in _annotation_groups(text) for index in group}
        isolated = "".join(
            _SPLIT_DELIMITER if char in _ANNOTATION_DELIMITERS and index not in complete else char
            for index, char in enumerate(text)
        )
        if isolated != text:
            node.replace_with(isolated)
            changed = True
    return (tree.html or "") if changed else html


def _clean_text_run(nodes: list[Any], counts: dict[str, int]) -> bool:
    """Clean the text nodes between two context breaks as one text.

    The nodes are read as one string, so a selector or an RGI tag tail in
    the next inline node still follows its base, and a removed character at
    the end of one node still stands between a base and a selector in the
    next. Annotation spans are found per node: one never crosses a tag. Each
    kept character stays in the node it came from.
    """
    texts = [node.text_content or "" for node in nodes]
    has_ansi = any(_ANSI_CONTROL_CHAR_RE.search(text) is not None for text in texts)
    has_unicode = any(not text.isascii() and _BODY_ANY_RE.search(text) for text in texts)
    if not has_ansi and not has_unicode:
        return False
    changed = False
    if has_ansi:
        cleaned_texts: list[str] = []
        for node, text in zip(nodes, texts):
            cleaned_text = _strip_ansi_controls(text, counts)
            cleaned_texts.append(cleaned_text)
            if cleaned_text != text:
                node.replace_with(cleaned_text)
                changed = True
        texts = cleaned_texts
    if not has_unicode:
        return changed
    spans: dict[int, int] = {}
    offset = 0
    for text in texts:
        _annotation_spans(text, offset, spans)
        offset += len(text)
    joined, kept = _scan("".join(texts), False, spans, counts)
    pair = 0
    node_start = 0
    for node, text in zip(nodes, texts):
        node_end = node_start + len(text)
        pieces: list[str] = []
        while pair < len(kept) and kept[pair] < node_end:
            stop = kept[pair + 1]
            pieces.append(joined[max(kept[pair], node_start):min(stop, node_end)])
            if stop > node_end:
                break
            pair += 2
        cleaned = "".join(pieces)
        if cleaned != text:
            node.replace_with(cleaned)
            changed = True
        node_start = node_end
    return changed


def _clean_element_attributes(node: Any, counts: dict[str, int]) -> bool:
    changed = False
    for name, value in node.attributes.items():
        if not value or (
            _ANSI_CONTROL_CHAR_RE.search(value) is None
            and (value.isascii() or _HEADER_RUN_RE.search(value) is None)
        ):
            continue
        cleaned: str | None
        if name in _URL_ATTRIBUTES:
            if value.isascii() or _HEADER_RUN_RE.search(value) is None:
                continue
            cleaned = _clean_url(value, counts)
        else:
            cleaned = _clean(value, False, True, counts)
        if cleaned is None:
            del node.attrs[name]
            changed = True
        elif cleaned != value:
            node.attrs[name] = cleaned
            changed = True
    return changed


def clean_html(html: str, stats: _Stats | None = None) -> str:
    """Run the pass over sanitized HTML as a tree; returns ``html`` itself if unchanged.

    Text nodes are cleaned in document order as one text per stretch
    between context breaks (block boundaries, ``br``, ``hr``, ``img``), so
    ``<span>❤</span>&#xFE0F;`` keeps its selector while one after a block
    boundary is removed. An annotation span never crosses a node (and
    ``isolate_annotation_groups`` keeps it inside one source node before
    sanitization). Attribute values are cleaned on their own; ``href`` and
    ``src`` keep their destination or are removed (see ``clean_url``).
    Entities are already decoded here, so text that is literally
    ``&#xFE0F;`` stays text. The caller re-sanitizes a changed result.
    """
    if not html or (
        _ANSI_CONTROL_CHAR_RE.search(html) is None
        and (html.isascii() or _HEADER_RUN_RE.search(html) is None)
        and ("&#" not in html or _HTML_ANSI_CANDIDATE_RE.search(html) is None)
    ):
        return html
    tree = _html_parser.parse_html(html)
    body = tree.body
    if body is None:
        return html
    counts: dict[str, int] = {}
    changed = False
    runs: list[list[Any]] = []
    current: list[Any] = []
    stack: list[tuple[Any, bool]] = [(body, False)]
    while stack:
        node, leaving = stack.pop()
        if leaving:
            if current:
                runs.append(current)
                current = []
            continue
        tag = node.tag
        if tag == "-text":
            current.append(node)
            continue
        if not tag or tag[0] in "-!#_":
            continue
        breaks = tag in _CONTEXT_BREAK_TAGS
        if breaks:
            if current:
                runs.append(current)
                current = []
            stack.append((node, True))
        if node.attributes and _clean_element_attributes(node, counts):
            changed = True
        children: list[Any] = []
        child = node.child
        while child is not None:
            children.append(child)
            child = child.next
        stack.extend((child, False) for child in reversed(children))
    if current:
        runs.append(current)
    for run in runs:
        if _clean_text_run(run, counts):
            changed = True
    _record(stats, counts)
    if not changed:
        return html
    return body.inner_html or ""
