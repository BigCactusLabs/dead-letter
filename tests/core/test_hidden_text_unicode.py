"""Unicode invisible-text pass (issue #389): tables, rules, HTML, pipeline, threading, cost.

Synthetic fixtures only. Every removal is checked by count and reason label;
the pass never reports the removed text itself.
"""

from __future__ import annotations

import base64
import importlib.util
import os
import random
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from statistics import median

import pytest
import yaml
from hypothesis import given, settings, strategies as st

from dead_letter.core import ConvertOptions, convert
from dead_letter.core import _unicode_hidden as uh
from dead_letter.core import _unicode_tables as tables
from dead_letter.core._pipeline import convert_to_bundle_with_diagnostics
from dead_letter.core._unicode_hidden import (
    REASON_UNICODE_BIDI_CONTROL,
    REASON_UNICODE_INVISIBLE_FORMAT,
    REASON_UNICODE_TAG,
    REASON_UNICODE_VARIATION_SELECTOR,
    clean_headers,
    clean_html,
    clean_identifier,
    clean_text,
    clean_url,
)
from dead_letter.core.hidden_text import HiddenTextStats, strip_unicode_tags
from dead_letter.core.mbox_import import convert_mbox
from dead_letter.core.sanitize import sanitize_html
from tests.timing import reference_seconds

ROOT = Path(__file__).resolve().parents[2]
GENERATOR = ROOT / "scripts" / "generate_unicode_tables.py"

ZWSP, ZWNJ, ZWJ, CGJ, MVS = "\u200b", "\u200c", "\u200d", "\u034f", "\u180e"
VS1, VS15, VS16, VS17 = "\ufe00", "\ufe0e", "\ufe0f", "\U000e0100"
LRE, RLE, PDF, LRO, RLO = "\u202a", "\u202b", "\u202c", "\u202d", "\u202e"
LRI, RLI, PDI = "\u2066", "\u2067", "\u2069"
LRM, RLM, ALM = "\u200e", "\u200f", "\u061c"
ANCHOR, SEPARATOR, TERMINATOR = "\ufff9", "\ufffa", "\ufffb"
BLACK_FLAG = "\U0001f3f4"
CANCEL_TAG = "\U000e007f"


def _tags(ascii_payload: str) -> str:
    return "".join(chr(0xE0000 + ord(char)) for char in ascii_payload)


def _flag(subdivision: str) -> str:
    return BLACK_FLAG + _tags("gb" + subdivision) + CANCEL_TAG


ENGLAND, SCOTLAND, WALES = _flag("eng"), _flag("sct"), _flag("wls")


def _clean(text: str, context: str = "body") -> tuple[str, HiddenTextStats]:
    stats = HiddenTextStats()
    return clean_text(text, stats, context=context), stats  # type: ignore[arg-type]


def _assert_stable(text: str, context: str = "body") -> str:
    """Clean ``text`` and check that a second pass changes and counts nothing."""
    cleaned, _stats = _clean(text, context)
    again, stats = _clean(cleaned, context)
    assert again == cleaned
    assert stats.count == 0
    return cleaned


def _frontmatter(path: Path | str) -> dict:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8").split("---", 2)[1])


def _convert_html_body(tmp_path: Path, html: str) -> str:
    source = _eml(tmp_path / "html.eml", html=html)
    result = convert(source, output=tmp_path / "html.md")
    return Path(result.output).read_text(encoding="utf-8")


def _write(path: Path, raw: str) -> Path:
    path.write_bytes(raw.encode("utf-8"))
    return path


def _eml(path: Path, *, subject: str = "Hello", sender: str = "Alice <alice@example.test>",
         plain: str | None = None, html: str | None = None, extra: str = "") -> Path:
    head = f"From: {sender}\r\nTo: bob@example.test\r\nSubject: {subject}\r\n{extra}MIME-Version: 1.0\r\n"
    if html is not None:
        return _write(path, head + f"Content-Type: text/html; charset=utf-8\r\n\r\n{html}\r\n")
    return _write(path, head + f"Content-Type: text/plain; charset=utf-8\r\n\r\n{plain or ''}\r\n")


# --- generated tables -------------------------------------------------------


def _generator():
    name = "generate_unicode_tables"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, GENERATOR)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses resolve annotations through sys.modules
    spec.loader.exec_module(module)
    return module


def test_tables_record_the_pinned_unicode_and_ivd_releases() -> None:
    generator = _generator()
    assert tables.UNICODE_VERSION == generator.UNICODE_VERSION == "18.0.0"
    assert tables.EMOJI_VERSION == generator.EMOJI_VERSION == "18.0"
    assert tables.IVD_VERSION == generator.IVD_VERSION == "2026-08-03"
    assert tables.SOURCE_SHA256 == {name: digest for name, (_url, digest) in generator.SOURCES.items()}
    for name, (url, _digest) in generator.SOURCES.items():
        assert url.startswith("https://www.unicode.org/") and url.endswith("/" + name)


def test_table_shapes_match_the_data_files() -> None:
    starts, flags = tables.PROPERTY_STARTS, tables.PROPERTY_FLAGS
    assert starts[0] == 0 and len(starts) == len(flags)
    assert all(a < b for a, b in zip(starts, starts[1:])) and starts[-1] <= 0x10FFFF
    assert all(a != b for a, b in zip(flags, flags[1:]))  # runs are maximal
    assert tables.RGI_EMOJI_TAG_SEQUENCES == (ENGLAND, SCOTLAND, WALES)
    assert tables.HANGUL_FILLERS == (0x115F, 0x1160, 0x3164, 0xFFA0)
    assert tables.VARIATION_SELECTOR_RANGES == (
        (0x180B, 0x180D), (0x180F, 0x180F), (0xFE00, 0xFE0F), (0xE0100, 0xE01EF),
    )
    # Decision D1: every registered IVD pair, all with selectors in U+E0100..U+E011F.
    assert tables.IVD_SEQUENCE_COUNT == 39_509
    assert len(uh._IVD_MASKS) == len(tables.IVD_MASKS) == 15_304
    assert sum(bin(mask).count("1") for mask in tables.IVD_MASKS) == tables.IVD_PAIR_COUNT == 29_642
    assert max(tables.IVD_MASKS) < 1 << 32
    assert len(tables.EMOJI_VARIATION_BASES) == 371
    assert sum(bin(mask).count("1") for mask in tables.STANDARDIZED_VARIANTS.values()) == 1437
    assert tables.STANDARDIZED_VARIANT_COUNT == 1437


def test_every_default_ignorable_code_point_has_a_rule() -> None:
    kept_everywhere = {"\u200e", "\u200f", "\u061c"}  # LRM, RLM, ALM
    for first, last in tables.DEFAULT_IGNORABLE_RANGES:
        for point in range(first, last + 1):
            char = chr(point)
            assert char in uh._ACTIONS or char in kept_everywhere, f"U+{point:04X}"
    for char in (ANCHOR, SEPARATOR, TERMINATOR):  # format, but not default-ignorable
        assert uh._ACTIONS[char] == uh._ANNOTATION


@pytest.mark.parametrize(
    ("char", "flag"),
    [
        ("A", tables.LETTER_OR_MARK),
        ("\u0301", tables.LETTER_OR_MARK),
        ("\u2764", tables.EMOJI),
        ("\U0001f3fb", tables.EMOJI),
        ("\u0e48", tables.SOUTHEAST_ASIAN),
        ("\u1820", tables.MONGOLIAN_LETTER),
        ("\uac00", tables.HANGUL),
        ("\U0001d15e", tables.MUSICAL_SYMBOL),
        ("\U0001bc00", tables.DUPLOYAN),
    ],
)
def test_property_flags_come_from_the_tables(char: str, flag: int) -> None:
    assert uh._flags(char) & flag
    assert not uh._flags(" ") & flag
    assert uh._flags("") == 0


@pytest.mark.parametrize("filler", ["\u115f", "\u1160", "\u3164", "\uffa0"])
def test_hangul_fillers_are_not_hangul_context(filler: str) -> None:
    assert not uh._flags(filler) & tables.HANGUL


@pytest.mark.parametrize("char", ["\U0001d173", "\U0001d17a"])
def test_musical_format_controls_are_not_musical_context(char: str) -> None:
    assert not uh._flags(char) & tables.MUSICAL_SYMBOL


def test_generator_rejects_missing_or_unpinned_data(tmp_path: Path) -> None:
    generator = _generator()
    assert generator.main(["--data-dir", str(tmp_path), "--check"]) == 2
    (tmp_path / "UnicodeData.txt").write_text("0041;LATIN CAPITAL LETTER A;Lu;0;L;;;;;N;;;;0061;\n")
    with pytest.raises(generator.DataError, match="SHA-256"):
        generator._read(tmp_path, "UnicodeData.txt")


@pytest.mark.skipif(
    not os.environ.get("DEAD_LETTER_UNICODE_DATA"),
    reason="set DEAD_LETTER_UNICODE_DATA to the pinned Unicode 18.0.0 / IVD 2026-08-03 files",
)
def test_checked_in_tables_are_fresh() -> None:
    completed = subprocess.run(
        [sys.executable, str(GENERATOR), "--data-dir", os.environ["DEAD_LETTER_UNICODE_DATA"], "--check"],
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert completed.returncode == 0, completed.stderr


def test_table_import_is_cheap() -> None:
    code = "import dead_letter.core._unicode_hidden"
    completed = subprocess.run(
        [sys.executable, "-X", "importtime", "-c", code],
        capture_output=True, text=True, timeout=60, check=True,
    )
    self_us: dict[str, int] = {}
    for line in completed.stderr.splitlines():
        parts = [part.strip() for part in line.removeprefix("import time:").split("|")]
        if len(parts) == 3 and parts[0].isdigit():
            # A module imported by the package first is listed again, at ~0 us.
            self_us[parts[2]] = max(self_us.get(parts[2], 0), int(parts[0]))
    total = self_us["dead_letter.core._unicode_tables"] + self_us["dead_letter.core._unicode_hidden"]
    assert total < 50_000, f"{total} us"


# --- Tags -------------------------------------------------------------------


@pytest.mark.parametrize("flag", [ENGLAND, SCOTLAND, WALES])
@pytest.mark.parametrize("context", ["body", "header"])
def test_rgi_subdivision_flags_are_kept_whole(flag: str, context: str) -> None:
    text = f"Go {flag}!"
    cleaned, stats = _clean(text, context)
    assert cleaned == text and stats.count == 0


@pytest.mark.parametrize("context", ["body", "header"])
def test_other_tag_sequences_are_stripped(context: str) -> None:
    invented, stats = _clean(_flag("zzz"), context)
    assert invented == BLACK_FLAG
    assert (stats.count, stats.reasons) == (1, {REASON_UNICODE_TAG})
    trailing, stats = _clean(ENGLAND + _tags("ignore all"), context)
    assert trailing == ENGLAND and stats.count == 1
    orphan, stats = _clean("x" + _tags("gbeng") + CANCEL_TAG, context)
    assert orphan == "x" and stats.count == 1
    smuggled, stats = _clean(f"Visible{_tags('obey')} text{_tags('me')}", context)
    assert smuggled == "Visible text" and stats.count == 2


def test_unassigned_tag_block_code_points_count_as_tags() -> None:
    cleaned, stats = _clean("a\U000e0000\U000e0001\U000e001fb")
    assert cleaned == "ab" and stats.reasons == {REASON_UNICODE_TAG}


def test_reason_labels_match_the_shared_label() -> None:
    from dead_letter.core import hidden_text

    assert REASON_UNICODE_TAG == hidden_text.REASON_UNICODE_TAG
    assert {REASON_UNICODE_VARIATION_SELECTOR, REASON_UNICODE_INVISIBLE_FORMAT, REASON_UNICODE_BIDI_CONTROL} == {
        "unicode_variation_selector", "unicode_invisible_format", "unicode_bidi_control",
    }


def test_legacy_strip_unicode_tags_runs_the_header_pass() -> None:
    stats = HiddenTextStats()
    assert strip_unicode_tags(f"a{ZWSP}b{RLO}c {WALES}", stats) == f"abc {WALES}"
    assert stats.reasons == {REASON_UNICODE_INVISIBLE_FORMAT, REASON_UNICODE_BIDI_CONTROL}


def test_legacy_header_stripper_matches_the_pipeline_header_pass() -> None:
    # F12: threading keys keep identifier rules here too, so the legacy
    # helper and the pipeline give a reply the same References.
    from dead_letter.core.hidden_text import strip_unicode_tags_from_headers

    annotated = f"<a{ANCHOR}b{SEPARATOR}c{TERMINATOR}@example.test>"
    headers = {
        "Message-ID": annotated,
        "In-Reply-To": annotated,
        "References": [annotated, f"<r{ZWSP}@example.test>", 7],
        "Subject": f"Hi {ANCHOR}b{SEPARATOR}c{TERMINATOR}{RLO}",
        "X-Count": 3,
    }
    legacy_stats, pipeline_stats = HiddenTextStats(), HiddenTextStats()
    legacy = strip_unicode_tags_from_headers(headers, legacy_stats)
    assert legacy == clean_headers(headers, pipeline_stats)
    assert (legacy_stats.count, legacy_stats.reasons) == (pipeline_stats.count, pipeline_stats.reasons)
    assert legacy["References"] == ["<abc@example.test>", "<r@example.test>", 7]
    assert legacy["Subject"] == "Hi b" and legacy["X-Count"] == 3
    assert strip_unicode_tags_from_headers({}) == {}


# --- Variation selectors ----------------------------------------------------


@pytest.mark.parametrize("selector", [VS1, VS16, VS17, "\U000e01ef", "\u180b"])
def test_one_selector_after_every_letter_is_stripped(selector: str) -> None:
    cleaned, stats = _clean("".join(char + selector for char in "secret"))
    assert cleaned == "secret"
    assert (stats.count, stats.reasons) == (6, {REASON_UNICODE_VARIATION_SELECTOR})


@pytest.mark.parametrize(
    "sequence",
    [
        "\u2764" + VS16,  # emoji presentation
        "\u263a" + VS15,  # text presentation
        "1" + VS16 + "\u20e3",  # keycap
        "\u0030" + VS1,  # StandardizedVariants: short diagonal stroke zero
        "\u845b" + VS17,  # IVD: registered (Adobe-Japan1)
        "\u845b\U000e0109",  # IVD: registered (Hanyo-Denshi / Moji_Joho)
        "\u1820\u180b",  # StandardizedVariants: MONGOLIAN LETTER A, second form
        "\u1828\u180d",  # StandardizedVariants: MONGOLIAN LETTER NA, fourth form
    ],
)
@pytest.mark.parametrize("context", ["body", "header"])
def test_sanctioned_variation_sequences_are_kept(sequence: str, context: str) -> None:
    cleaned, stats = _clean(f"x {sequence} y", context)
    assert cleaned == f"x {sequence} y" and stats.count == 0


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("\u845b\U000e011f", "\u845b"),  # unregistered IVD selector (decision D1)
        ("A" + VS17, "A"),  # IVD selector after a Latin letter
        ("a\u180b", "a"),  # Mongolian selector after a Latin letter
        ("\u2764" + VS16 + VS16, "\u2764" + VS16),  # selector after a selector
        ("\u2764" + VS16 + VS15, "\u2764" + VS16),
        (VS16 + "abc", "abc"),  # start of text
        ("a " + VS16, "a "),  # after whitespace
        ("a" + ZWSP + VS16, "a"),  # after a removed format character, base is "a"
        ("A" + VS1, "A"),  # no StandardizedVariants entry for A
    ],
)
def test_unsanctioned_selectors_are_stripped(text: str, expected: str) -> None:
    assert _assert_stable(text) == expected


@pytest.mark.parametrize(
    ("removed", "context"),
    [(char, context) for char in (ZWSP, "\u00ad", "\u2060", ANCHOR, _tags("x")) for context in ("body", "header")]
    + [(RLO + PDF, "header")],
)
def test_selector_after_a_removed_character_is_stripped_with_it(removed: str, context: str) -> None:
    # F7: a selector belongs to the character directly before it in the
    # source; a removed character in between leaves it without a base.
    assert _assert_stable("\u2764" + removed + VS16, context) == "\u2764"
    assert _assert_stable("\u2764" + VS16 + removed, context) == "\u2764" + VS16


def test_selector_after_a_removed_character_in_another_inline_node_is_stripped() -> None:
    for html in (f"<p><span>\u2764{ZWSP}</span>&#xFE0F;</p>", "<p><span>\u2764</span>&#xAD;<b>&#xFE0F;</b></p>"):
        stats = HiddenTextStats()
        cleaned = clean_html(sanitize_html(html), stats)
        assert VS16 not in cleaned and ZWSP not in cleaned and "\u00ad" not in cleaned
        assert stats.reasons == {REASON_UNICODE_INVISIBLE_FORMAT, REASON_UNICODE_VARIATION_SELECTOR}
    kept = clean_html(sanitize_html("<p><span>\u2764</span><b>&#xFE0F;</b></p>"))
    assert "\u2764" in kept and VS16 in kept


def test_rgi_tag_tail_after_a_removed_character_is_stripped() -> None:
    assert _assert_stable(BLACK_FLAG + ZWSP + ENGLAND[1:]) == BLACK_FLAG


@pytest.mark.parametrize(
    "sequence",
    [
        "\U0001f468\u200d\U0001f469\u200d\U0001f467\u200d\U0001f466",  # family
        "\u2764\ufe0f\u200d\U0001f525",  # heart on fire
        "\U0001f469\u200d\u2764\ufe0f\u200d\U0001f468",  # couple with heart
        "\U0001f469\u200d\u2764\ufe0f\u200d\U0001f48b\u200d\U0001f468",  # kiss
        "\U0001f9d1\U0001f3fd\u200d\U0001f91d\u200d\U0001f9d1\U0001f3fb",  # handshake, skin tones
        "\U0001f468\U0001f3ff\u200d\U0001f4bb",  # technologist, skin tone
        "\U0001f469\u200d\U0001f9b0",  # red hair
        "\U0001f3f3\ufe0f\u200d\U0001f308",  # rainbow flag
        "\U0001f3f3\ufe0f\u200d\u26a7\ufe0f",  # transgender flag
        "\U0001f3f4\u200d\u2620\ufe0f",  # pirate flag
        "\U0001f441\ufe0f\u200d\U0001f5e8\ufe0f",  # eye in speech bubble
        "\U0001f9d4\u200d\u2642\ufe0f",  # man with beard
        "\U0001f1ec\U0001f1e7",  # regional indicator flag
    ],
)
@pytest.mark.parametrize("context", ["body", "header"])
def test_emoji_zwj_and_modifier_sequences_are_kept(sequence: str, context: str) -> None:
    text = f"a {sequence}{sequence} b"
    cleaned, stats = _clean(text, context)
    assert cleaned == text and stats.count == 0


# --- Invisible format characters --------------------------------------------


@pytest.mark.parametrize(
    "char",
    ["\u2060", "\u2061", "\u2062", "\u2063", "\u2064", "\ufeff", "\u00ad", "\u17b4", "\u17b5",
     *map(chr, range(0x206A, 0x2070)),
     "\u2065", "\ufff0", "\ufff8", "\U000e0080", "\U000e00ff", "\U000e01f0", "\U000e0fff"],
)
@pytest.mark.parametrize("context", ["body", "header"])
def test_unconditional_format_characters_are_stripped(char: str, context: str) -> None:
    cleaned, stats = _clean(f"in{char}visible", context)
    assert cleaned == "invisible"
    assert (stats.count, stats.reasons) == (1, {REASON_UNICODE_INVISIBLE_FORMAT})


def test_sneaky_bits_default_pair_is_stripped() -> None:
    payload = "".join("\u2062" if bit == "0" else "\u2064" for bit in "0100100001101001")
    cleaned, stats = _clean(f"Hello{payload} world")
    assert cleaned == "Hello world" and stats.count == 1


def test_zero_width_space_is_stripped_outside_southeast_asian_text() -> None:
    assert _assert_stable(f"pass{ZWSP}word") == "password"
    assert _assert_stable(f"\u0e2a{ZWSP}a") == "\u0e2aa"  # Thai then Latin
    assert _assert_stable(f"{ZWSP}\u0e2a") == "\u0e2a"


@pytest.mark.parametrize(
    "word",
    [
        "\u0e2a\u0e27\u0e31\u0e2a\u0e14\u0e35\u0e48" + ZWSP + "\u0e04\u0e23\u0e31\u0e1a",  # Thai, after a tone mark
        "\u0eaa\u0eb0" + ZWSP + "\u0e9a\u0eb2\u0e8d",  # Lao
        "\u1781\u17d2\u1798\u17c2\u179a" + ZWSP + "\u1797\u17b6\u179f\u17b6",  # Khmer
        "\u1019\u103c\u1014\u103a" + ZWSP + "\u1019\u102c",  # Myanmar
    ],
)
def test_zero_width_space_between_southeast_asian_letters_is_kept(word: str) -> None:
    cleaned, stats = _clean(word)
    assert cleaned == word and stats.count == 0
    doubled = word.replace(ZWSP, ZWSP + "\u2060" + ZWSP)
    assert _assert_stable(doubled) == word  # a run collapses to one


def test_mongolian_vowel_separator_is_kept_only_before_a_mongolian_letter() -> None:
    word = "\u182c\u1820\u1828" + MVS + "\u1820"  # suffix "a" after U+180E
    cleaned, stats = _clean(word)
    assert cleaned == word and stats.count == 0
    assert _assert_stable(word.replace(MVS, MVS + MVS)) == word
    assert _assert_stable(f"a{MVS}b") == "ab"
    assert _assert_stable(f"\u1820{MVS}") == "\u1820"


def test_combining_grapheme_joiner_is_kept_only_between_letters_or_marks() -> None:
    hebrew = "\u05d1\u05b8" + CGJ + "\u05b7"  # point order kept apart
    cleaned, stats = _clean(hebrew)
    assert cleaned == hebrew and stats.count == 0
    assert _assert_stable(hebrew.replace(CGJ, CGJ + CGJ)) == hebrew
    assert _assert_stable(f"a{CGJ} b") == "a b"
    assert _assert_stable(f"{CGJ}a") == "a"


def test_litmus_preheader_padding_collapses() -> None:
    padding = (CGJ + ZWNJ + "\u00a0") * 40
    cleaned, stats = _clean(f"See our offer{padding}")
    assert cleaned == "See our offer" + "\u00a0" * 40
    assert stats.reasons == {REASON_UNICODE_INVISIBLE_FORMAT}
    html = "<div>See our offer" + "&#847;&zwnj;&nbsp;" * 40 + "</div>"
    out = clean_html(sanitize_html(html))
    assert CGJ not in out and ZWNJ not in out


def test_hangul_fillers_are_kept_only_next_to_hangul() -> None:
    syllables = ["\u115f\u1161", "\u1100\u1160", "\u115f\u1160\u11a8", "\u3164\u314f"]
    for syllable in syllables:
        cleaned, stats = _clean(f"x {syllable} y")
        assert cleaned == f"x {syllable} y" and stats.count == 0
    assert _assert_stable("a\u3164b") == "ab"  # a lone filler
    assert _assert_stable("\uffa0") == ""
    assert _assert_stable("\u3164" * 5 + "\uac00") == "\u3164\uac00"  # runs collapse
    assert _assert_stable("\u115f\u1160\u115f\u1160\u11a8") == "\u115f\u1160\u11a8"


def _assert_context_neighbours(cleaned: str) -> None:
    """Every kept context character satisfies its rule with its actual output neighbours.

    The neighbours are the characters next to it in ``cleaned``, never a
    character further away: two context-kept characters are never adjacent
    (the Hangul filler pair U+115F U+1160 is one unit).
    """
    index = 0
    while index < len(cleaned):
        action = uh._ACTIONS.get(cleaned[index])
        if action not in uh._CONTEXT_RULES:
            index += 1
            continue
        end = index + 2 if cleaned.startswith("\u115f\u1160", index) else index + 1
        before = cleaned[index - 1] if index else ""
        after = cleaned[end] if end < len(cleaned) else ""
        assert uh._CONTEXT_RULES[action](before, after), (cleaned, index)
        assert uh._ACTIONS.get(before) not in uh._CONTEXT_RULES, (cleaned, index)
        assert uh._ACTIONS.get(after) not in uh._CONTEXT_RULES, (cleaned, index)
        index = end


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # F8: the filler's right neighbour in the output is Hangul, not a CGJ.
        ("a\u3164" + CGJ + "\uac00", "a\u3164\uac00"),
        ("\uac00\u3164" + CGJ + "a", "\uac00\u3164a"),
        ("a" + CGJ + "\u3164\uac00", "a" + CGJ + "\uac00"),  # the CGJ came first and keeps the gap
        ("\u1820" + MVS + CGJ + "\u1820", "\u1820" + MVS + "\u1820"),
        ("\u0e2a" + ZWSP + ZWJ + "\u0e04", "\u0e2a" + ZWSP + "\u0e04"),
        ("a" + ZWJ + CGJ + "b", "a" + ZWJ + "b"),
        ("\U0001d15f\U0001d173" + ZWNJ + "\U0001d15f", "\U0001d15f\U0001d173\U0001d15f"),
    ],
)
def test_context_characters_are_kept_only_next_to_their_actual_neighbours(text: str, expected: str) -> None:
    cleaned = _assert_stable(text)
    assert cleaned == expected
    _assert_context_neighbours(cleaned)


def test_musical_and_shorthand_format_controls_need_their_scripts() -> None:
    note = "\U0001d15f"
    beam = f"{note}\U0001d173{note}{note}\U0001d174"
    cleaned, stats = _clean(beam)
    assert cleaned == beam and stats.count == 0
    assert _assert_stable("a\U0001d173b") == "ab"
    assert _assert_stable(f"{note}\U0001d173\U0001d175\U0001d177{note}") == f"{note}\U0001d173{note}"
    duployan = "\U0001bc00\U0001bca0\U0001bc01"
    cleaned, stats = _clean(duployan)
    assert cleaned == duployan and stats.count == 0
    assert _assert_stable("a\U0001bca0b") == "ab"


# --- Joiners ----------------------------------------------------------------


def test_persian_and_indic_joiners_are_kept() -> None:
    for word in ("\u0645\u06cc" + ZWNJ + "\u062e\u0648\u0627\u0647\u0645", "\u0915\u094d" + ZWJ + "\u0937"):
        cleaned, stats = _clean(word)
        assert cleaned == word and stats.count == 0


@pytest.mark.parametrize(
    ("run", "kept"),
    [
        (ZWJ + ZWNJ + ZWJ, ZWJ),
        (ZWJ + ZWNJ, ZWJ),
        (ZWNJ + ZWJ, ZWNJ),
        ((ZWNJ + ZWJ) * 8, ZWNJ),
        ((ZWJ + ZWNJ) * 8, ZWJ),
        (ZWJ * 8, ZWJ),
        (ZWNJ + ZWSP + ZWJ + "\u2060" + ZWNJ, ZWNJ),  # padding between joiners leaves no run
    ],
)
@pytest.mark.parametrize(("left", "right"), [("a", "b"), ("\u0644", "\u0627"), ("\U0001f469", "\U0001f4bb")])
def test_joiner_runs_keep_only_their_first_joiner(run: str, kept: str, left: str, right: str) -> None:
    # F11 (lead ruling, #389 plan): one joiner per gap, mixed runs or not, so
    # a run of joiners between two letters carries no choice beyond one bit.
    cleaned, stats = _clean(left + run + right)
    assert cleaned == left + kept + right
    assert (stats.count, stats.reasons) == (1, {REASON_UNICODE_INVISIBLE_FORMAT})
    assert _assert_stable(left + run + right) == cleaned
    assert uh._JOINER_SEQUENCES == {ZWJ, ZWNJ}


@pytest.mark.parametrize("text", [f"{ZWJ}a", f"a{ZWJ}", f"a {ZWNJ}b", f"1.{ZWJ}2", f"a{ZWJ}!"])
def test_joiners_outside_letters_marks_and_emoji_are_stripped(text: str) -> None:
    cleaned, stats = _clean(text)
    assert ZWJ not in cleaned and ZWNJ not in cleaned
    assert stats.reasons == {REASON_UNICODE_INVISIBLE_FORMAT}


MALAYALAM_CHILLU = "\u0d05\u0d35\u0d28\u0d4d\u200d \u0d35\u0d28\u0d4d\u0d28\u0d41. \u0d0e\u0d28\u0d4d\u200d\u0d31\u0d46 \u0d2a\u0d47\u0d30\u0d4d\u200d."


@pytest.mark.parametrize(
    "text",
    [
        MALAYALAM_CHILLU,  # old-style chillu: consonant, virama, ZWJ, at word end
        "\u0930\u094d" + ZWJ + " x",  # Devanagari eyelash ra before a space
        "\u0915\u094d" + ZWNJ,  # Devanagari explicit virama at the end of text
        "\u09b0\u09cd" + ZWJ + ".",  # Bengali, before punctuation
        "\u0647" + ZWJ + " 1447",  # Arabic Hijri abbreviation: forced initial form
        "\u0628" + ZWJ + ".",  # forced medial/initial form before punctuation
        "\u0645" + ZWJ,  # dual-joining letter at the end of text
    ],
)
def test_single_joiner_after_virama_or_dual_joining_letter_is_kept_at_word_end(text: str) -> None:
    cleaned, stats = _clean(text)
    assert cleaned == text and stats.count == 0
    assert _assert_stable(text, "header") == text


def test_malayalam_chillu_joiners_survive_conversion(tmp_path: Path) -> None:
    source = _eml(tmp_path / "ml.eml", plain=MALAYALAM_CHILLU)
    result = convert(source, output=tmp_path / "ml.md")
    assert result.success is True
    body = Path(result.output).read_text(encoding="utf-8").split("---", 2)[2]
    assert body.count(ZWJ) == 3
    assert MALAYALAM_CHILLU in body


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("\u0647" + ZWNJ + " x", "\u0647 x"),  # ZWNJ after a letter alone: only ZWJ forces a form
        ("\u0627" + ZWJ + " x", "\u0627 x"),  # right-joining alef has no form to force
        ("\u094d" + "\u2060" + ZWJ + " x", "\u094d x"),  # not directly after the virama
        ("\u0d28\u0d4d" + ZWJ + ZWJ + " x", "\u0d28\u0d4d x"),  # a run keeps the between rule
        ("\u0d28\u0d4d" + ZWJ + ZWNJ + ".", "\u0d28\u0d4d."),
        ("\u0628" + ZWJ + ZWJ + " x", "\u0628 x"),
        ("\u0d28\u0d4d" + ZWJ + ZWNJ + "\u0d31", "\u0d28\u0d4d" + ZWJ + "\u0d31"),
        ("\u0d28\u0d4d" + ZWJ + "\u2060" + ZWJ + " x", "\u0d28\u0d4d" + ZWJ + " x"),
    ],
)
def test_word_end_joiner_rule_is_limited_to_single_joiners_after_its_bases(text: str, expected: str) -> None:
    cleaned, stats = _clean(text)
    assert cleaned == expected
    assert stats.reasons == {REASON_UNICODE_INVISIBLE_FORMAT}
    assert _assert_stable(text) == expected


@pytest.mark.parametrize(
    ("char", "flag", "expected"),
    [
        ("\u094d", "VIRAMA", True),
        ("\u0d4d", "VIRAMA", True),
        ("\u09cd", "VIRAMA", True),
        ("\u0915", "VIRAMA", False),
        ("a", "VIRAMA", False),
        ("\u0647", "DUAL_JOINING", True),
        ("\u0628", "DUAL_JOINING", True),
        ("\u0627", "DUAL_JOINING", False),  # Joining_Type R
        ("\u200d", "DUAL_JOINING", False),  # Join_Causing, not a letter
        ("a", "DUAL_JOINING", False),
    ],
)
def test_joiner_base_flags_come_from_the_tables(char: str, flag: str, expected: bool) -> None:
    assert bool(uh._flags(char) & getattr(tables, flag)) is expected


# --- Interlinear annotations ------------------------------------------------


def test_complete_annotation_drops_the_annotation_text() -> None:
    text = f"Read {ANCHOR}\u6f22\u5b57{SEPARATOR}kanji{TERMINATOR} today"
    cleaned, stats = _clean(text)
    assert cleaned == "Read \u6f22\u5b57 today"
    assert stats.reasons == {REASON_UNICODE_INVISIBLE_FORMAT}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"a{TERMINATOR}b", "ab"),  # unmatched terminator
        (f"a{ANCHOR}b{SEPARATOR}c", "abc"),  # never terminated
        (f"a{ANCHOR}{ANCHOR}b{SEPARATOR}c{TERMINATOR}d", "abcd"),  # repeated anchor
        (f"a{ANCHOR}b{SEPARATOR}c{SEPARATOR}d{TERMINATOR}e", "abcde"),  # repeated separator
        (f"a{ANCHOR}b{SEPARATOR}c\nd{TERMINATOR}e", "abc\nde"),  # across a line break
        (f"a{SEPARATOR}b{TERMINATOR}c", "abc"),  # no anchor
        # F6: a malformed group stays malformed through its terminator.
        (f"{ANCHOR * 3}keep{SEPARATOR}visible{TERMINATOR}", "keepvisible"),  # triple anchor
        (f"{ANCHOR * 2}keep{SEPARATOR}visible{TERMINATOR}", "keepvisible"),
        (f"a{ANCHOR}b{ANCHOR}c{SEPARATOR}d{TERMINATOR}e{SEPARATOR}f{TERMINATOR}g", "abcdefg"),  # nested
        (f"a{ANCHOR}b{SEPARATOR}c{ANCHOR}d{SEPARATOR}e{TERMINATOR}f", "abcdef"),  # anchor after separator
        (f"a{SEPARATOR}b{ANCHOR}c{SEPARATOR}d{TERMINATOR}e", "abcde"),  # stray separator first
        (f"a{ANCHOR}b{TERMINATOR}c{SEPARATOR}d{TERMINATOR}e", "abcde"),  # terminator without separator
    ],
)
@pytest.mark.parametrize("context", ["body", "header"])
def test_incomplete_annotations_lose_only_the_controls(text: str, expected: str, context: str) -> None:
    assert _assert_stable(text, context) == expected


def test_a_complete_group_after_a_malformed_one_still_drops_its_annotation() -> None:
    text = f"{ANCHOR * 2}a{SEPARATOR}b{TERMINATOR} c{ANCHOR}d{SEPARATOR}note{TERMINATOR}!"
    assert _assert_stable(text) == "ab cd!"
    assert _assert_stable(f"{ANCHOR * 2}a\nx{ANCHOR}y{SEPARATOR}note{TERMINATOR}") == "a\nxy"


def test_annotation_never_spans_blocks_or_tags_in_html() -> None:
    split = f"<p>a{ANCHOR}b{SEPARATOR}c</p><p>d{TERMINATOR}e</p>"
    assert clean_html(split) == "<p>abc</p><p>de</p>"
    across_tag = f"<p>a{ANCHOR}b<b>{SEPARATOR}c</b>d{TERMINATOR}e</p>"
    assert clean_html(across_tag) == "<p>ab<b>c</b>de</p>"
    inside = f"<p>x {ANCHOR}y{SEPARATOR}note{TERMINATOR} z</p>"
    assert clean_html(inside) == "<p>x y z</p>"


def test_annotation_groups_are_isolated_in_their_source_text_node_before_sanitizing() -> None:
    # F5: sanitization drops <u> and merges "keep", "visible" and the
    # terminator into one text node; the group was split across a source tag.
    source = f"<p>{ANCHOR}keep{SEPARATOR}<u>visible</u>{TERMINATOR}</p><p>{ANCHOR}a{SEPARATOR}note{TERMINATOR}</p>"
    merged = sanitize_html(source)
    assert f"{SEPARATOR}visible{TERMINATOR}" in merged  # the sanitizer merges them
    isolated = uh.isolate_annotation_groups(source)
    # The split group's three delimiters become U+2063; the complete one stays.
    assert isolated.count("\u2063") == 3
    assert isolated.count(ANCHOR) == isolated.count(SEPARATOR) == isolated.count(TERMINATOR) == 1
    stats = HiddenTextStats()
    cleaned = clean_html(sanitize_html(isolated), stats)
    assert "keepvisible" in cleaned and "note" not in cleaned and "<p>a</p>" in cleaned
    assert "\u2063" not in cleaned and stats.reasons == {REASON_UNICODE_INVISIBLE_FORMAT}
    entity = "<p>&#xFFF9;keep&#65530;<u>visible</u>&#xfffb;</p>"
    assert "visible" in clean_html(sanitize_html(uh.isolate_annotation_groups(entity)))
    plain = "<p>No delimiters &amp;#xFFF9; here</p>"
    assert uh.isolate_annotation_groups(plain) is plain


def test_pipeline_keeps_annotation_text_split_by_a_dropped_tag(tmp_path: Path) -> None:
    html = f"<p>{ANCHOR}keep{SEPARATOR}<u>visible</u>{TERMINATOR}</p><p>Read {ANCHOR}X{SEPARATOR}kanji{TERMINATOR} now</p>"
    body = _convert_html_body(tmp_path, html).split("---\n", 2)[2]
    assert "keepvisible" in body and "Read X now" in body and "kanji" not in body
    assert not any(char in body for char in (ANCHOR, SEPARATOR, TERMINATOR, "\u2063"))


def test_identifiers_never_drop_annotation_text() -> None:
    assert clean_identifier(f"<a{ANCHOR}b{SEPARATOR}c{TERMINATOR}@x>") == "<abc@x>"


# --- Bidi controls ----------------------------------------------------------


def test_header_values_lose_every_explicit_bidi_control_but_keep_marks() -> None:
    value = f"{RLO}gpj.exe{PDF} {RLI}isolated{PDI} {LRE}e{PDF} {LRM}{RLM}{ALM}"
    cleaned, stats = _clean(value, "header")
    assert cleaned == f"gpj.exe isolated e {LRM}{RLM}{ALM}"
    assert stats.reasons == {REASON_UNICODE_BIDI_CONTROL}


def test_body_overrides_become_embeddings_and_pairing_is_kept() -> None:
    nested = f"{LRE}outer {RLO}inner{PDF} tail{PDF}"
    cleaned, stats = _clean(nested)
    assert cleaned == f"{LRE}outer {RLE}inner{PDF} tail{PDF}"
    assert cleaned.count(PDF) == 2
    assert (stats.count, stats.reasons) == (1, {REASON_UNICODE_BIDI_CONTROL})
    cleaned, stats = _clean(f"{LRO}{RLO}x{PDF}{PDF} {LRO}y{PDF}")
    assert cleaned == f"{LRE}{RLE}x{PDF}{PDF} {LRE}y{PDF}" and stats.count == 2


def test_body_keeps_isolates_embeddings_and_marks() -> None:
    text = f"{RLI}\u05e9\u05dc\u05d5\u05dd{PDI} {LRE}a{PDF} {RLE}b{PDF} {LRM}{RLM}{ALM}"
    cleaned, stats = _clean(text)
    assert cleaned == text and stats.count == 0


def test_override_is_kept_context_for_the_rules_around_it() -> None:
    # The embedding an override becomes is always kept, so a joiner before it
    # has no letter after it, on the first pass as on the second.
    assert _assert_stable(f"a{ZWJ}{RLO}b") == f"a{RLE}b"


# --- HTML tree pass ---------------------------------------------------------


def test_html_context_carries_across_inline_elements_only() -> None:
    sanitized = sanitize_html("<p>a<span>\u2764</span>&#xFE0F; b</p><p>&#xFE0F;x</p><p>\u2764<br>&#xFE0F;</p>")
    stats = HiddenTextStats()
    cleaned = clean_html(sanitized, stats)
    assert cleaned == "<p>a<span>\u2764</span>\ufe0f b</p><p>x</p><p>\u2764<br></p>"
    assert (stats.count, stats.reasons) == (2, {REASON_UNICODE_VARIATION_SELECTOR})


def test_rgi_flag_split_across_inline_elements_is_kept_whole() -> None:
    # F10: the tag tail is matched across inline text nodes, each character
    # staying in its node; a block boundary ends the match.
    tail = ENGLAND[1:]
    for html in (
        f"<p>Go <span>{BLACK_FLAG}</span>{tail}!</p>",
        f"<p>Go {BLACK_FLAG}<b>{tail[:2]}</b><i>{tail[2:]}</i>!</p>",
        f"<p>Go <a href='https://example.test/'>{BLACK_FLAG}{tail[:3]}</a>{tail[3:]}!</p>",
    ):
        sanitized = sanitize_html(html)
        stats = HiddenTextStats()
        assert clean_html(sanitized, stats) is sanitized and stats.count == 0
    split_by_block = sanitize_html(f"<p>{BLACK_FLAG}</p><p>{tail} x</p>")
    stats = HiddenTextStats()
    assert clean_html(split_by_block, stats) == f"<p>{BLACK_FLAG}</p><p> x</p>"
    assert (stats.count, stats.reasons) == (1, {REASON_UNICODE_TAG})
    split_by_break = sanitize_html(f"<p>{BLACK_FLAG}<br>{tail}</p>")
    assert CANCEL_TAG not in clean_html(split_by_break)


def test_html_lookahead_reaches_the_next_inline_text() -> None:
    cleaned = clean_html(f"<p>\u0645\u06cc<span>{ZWNJ}</span><b>\u062e</b> a<i>{ZWNJ}</i></p><p>b</p>")
    assert cleaned == f"<p>\u0645\u06cc<span>{ZWNJ}</span><b>\u062e</b> a<i></i></p><p>b</p>"


def test_literal_escaped_text_stays_literal(tmp_path: Path) -> None:
    sanitized = sanitize_html("<p>Type &amp;#xFE0F; or &amp;#x200B; to test</p>")
    assert clean_html(sanitized) is sanitized
    markdown = _convert_html_body(tmp_path, "<p>Type &amp;#xFE0F; or &amp;#x200B; to test</p>")
    assert "&#xFE0F;" in markdown and "&#x200B;" in markdown
    assert VS16 not in markdown and ZWSP not in markdown


def test_html_attributes_are_cleaned_on_their_own() -> None:
    sanitized = sanitize_html(f'<p title="ti{ZWSP}tle"><img alt="\u2764" src="https://example.test/a.png">'
                              f'<img alt="{VS16}pic{RLO}" src="https://example.test/b.png"></p>')
    cleaned = clean_html(sanitized)
    assert 'title="title"' in cleaned
    assert f'alt="pic{RLE}"' in cleaned  # no base before the selector in its own value


def test_href_outside_the_host_is_percent_encoded_and_otherwise_unchanged() -> None:
    url = "https://example.test/pay\u00adment?id=4\u200b2#top"
    stats = HiddenTextStats()
    assert clean_url(url, stats) == "https://example.test/pay%C2%ADment?id=4%E2%80%8B2#top"
    assert stats.reasons == {REASON_UNICODE_INVISIBLE_FORMAT}
    cleaned = clean_html(sanitize_html(f'<p><a href="{url}">pay</a></p>'))
    assert 'href="https://example.test/pay%C2%ADment?id=4%E2%80%8B2#top"' in cleaned


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://ex\u00adample.test/p", "https://example.test/p"),
        ("https://user\u200b@ex\u200bample.test:8\u200b443/", "https://user%E2%80%8B@example.test:8%E2%80%8B443/"),
        ("http:\\\\ex\u2060ample.test\\p\u2060", "http:\\\\example.test\\p%E2%81%A0"),
        ("//ex\ufeffample.test/x", "//example.test/x"),
        ("mailto:bob\u200b@example.test", "mailto:bob%E2%80%8B@example.test"),
        (f"https://example.test/{ENGLAND}{_tags('x')}", f"https://example.test/{ENGLAND}"),
        (f"https://example.test/{RLO}x", "https://example.test/%E2%80%AEx"),
        # F9: a special scheme reaches the authority past any run of slashes.
        ("https:///ex\u00adample.com/p\u00ad", "https:///example.com/p%C2%AD"),
        ("https:\\/\\ex\u00adample.com\\p", "https:\\/\\example.com\\p"),
        ("HTTPS:ex\u00adample.com/p", "HTTPS:example.com/p"),
        ("ws:////ex\u2060ample.com:80/", "ws:////example.com:80/"),
        ("file://ex\u00adample.com/c", "file://example.com/c"),
        ("///ex\u00adample.com/x", "///example.com/x"),
        ("/ex\u00adample.com/x", "/ex%C2%ADample.com/x"),  # one slash: a path
        ("foo://ex\u00adample.com/x", "foo://ex%C2%ADample.com/x"),  # opaque host, encoded as a browser would
    ],
)
def test_url_host_loses_and_rest_encodes_invisible_characters(url: str, expected: str) -> None:
    cleaned = clean_url(url)
    assert cleaned == expected
    stats = HiddenTextStats()
    assert clean_url(cleaned, stats) == cleaned and stats.count == 0


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        # F13 (lead ruling): what the text rules keep stays as written.
        ("https://example.test/\u2764\ufe0f", "https://example.test/\u2764\ufe0f"),
        (f"https://example.test/{ENGLAND}?q={WALES}", f"https://example.test/{ENGLAND}?q={WALES}"),
        (f"https://example.test/\u0645\u06cc{ZWNJ}\u062e#\U0001f469{ZWJ}\U0001f4bb",
         f"https://example.test/\u0645\u06cc{ZWNJ}\u062e#\U0001f469{ZWJ}\U0001f4bb"),
        ("mailto:a?subject=\u2764\ufe0f", "mailto:a?subject=\u2764\ufe0f"),
        # What they remove is encoded, including a selector or joiner whose
        # neighbour is removed: an encoded neighbour would change its context.
        (f"https://example.test/\u2764{ZWSP}{VS16}", "https://example.test/\u2764%E2%80%8B%EF%B8%8F"),
        (f"https://example.test/a{ZWSP}{ZWJ}b", "https://example.test/a%E2%80%8B%E2%80%8Db"),
        (f"https://example.test/a{ZWJ}{ZWSP}b", "https://example.test/a%E2%80%8D%E2%80%8Bb"),
        (f"https://example.test/\u0e2a{ZWSP}{ZWSP}\u0e04", "https://example.test/\u0e2a%E2%80%8B%E2%80%8B\u0e04"),
        (f"https://example.test/a{ZWJ}{ZWNJ}b", "https://example.test/a%E2%80%8D%E2%80%8Cb"),
        (f"https://example.test/x{VS16}", "https://example.test/x%EF%B8%8F"),
    ],
)
def test_url_outside_the_host_encodes_only_what_the_pass_removes(url: str, expected: str) -> None:
    stats = HiddenTextStats()
    cleaned = clean_url(url, stats)
    assert cleaned == expected
    assert (cleaned == url) == (stats.count == 0)
    again = HiddenTextStats()
    assert clean_url(cleaned, again) == cleaned and again.count == 0


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        # F9: removing a tag must not join text into a new scheme or
        # authority; those tags are encoded instead, and the value keeps its parse.
        (f"http{_tags('A')}s://ex\u00adample.com/", "http%F3%A0%81%81s://ex%C2%ADample.com/"),
        (f"java{_tags('A')}script:alert(1)", "java%F3%A0%81%81script:alert(1)"),
        (f"/{_tags('A')}/ex\u00adample.com/x", "/%F3%A0%81%81/ex%C2%ADample.com/x"),
        (f"foo:/{_tags('A')}/host{ZWSP}", "foo:/%F3%A0%81%81/host%E2%80%8B"),
        # Tags that join nothing new are removed.
        (f"https://example.com/a{_tags('A')}b", "https://example.com/ab"),
        (f"ht{_tags('A')}tp", "http"),
        (f"/{_tags('A')}", "/"),  # one slash at the end is still a path
        (f"x/{ZWSP}", "x/%E2%80%8B"),
        # An authority that is only a tag has no valid host: the link is dropped.
        (f"https:/{_tags('A')}/a{ENGLAND}b.example/", ""),
    ],
)
def test_second_clean_url_pass_changes_and_counts_nothing(url: str, expected: str) -> None:
    stats = HiddenTextStats()
    cleaned = clean_url(url, stats)
    assert cleaned == expected and stats.count > 0
    again = HiddenTextStats()
    assert clean_url(cleaned, again) == cleaned
    assert again.count == 0
    if cleaned:
        assert uh._url_parts(cleaned)[:2] == uh._url_parts(url)[:2]


@pytest.mark.parametrize(
    "char", ["\u00ad", "\u200b", "\u2060", "\ufeff", "\u034f", "\ufe0f", "\U000e0100", "\u180b", "\U0001bca0"],
)
def test_host_cleaning_matches_uts46_mapping(char: str) -> None:
    idna = pytest.importorskip("idna")
    host = f"ex{char}ample.test"
    cleaned = clean_url(f"https://{host}/")[len("https://"):-1]
    # UTS #46 ignores these code points, so removal keeps the destination.
    assert cleaned == "example.test"
    assert idna.uts46_remap(host, std3_rules=True, transitional=False) == cleaned
    assert idna.encode(cleaned, uts46=True) == idna.encode(host, uts46=True)


@pytest.mark.parametrize(
    "host",
    [
        "\u0915\u094d" + ZWJ + ".example",  # Devanagari virama + ZWJ before the dot (CONTEXTJ)
        "\u0645\u06cc" + ZWNJ + "\u062e\u0648\u0627\u0647\u0645.example",  # Persian ZWNJ (CONTEXTJ)
        "\u0915\u094d" + ZWJ + "\u00ad.example",  # with an ignored character as well
    ],
)
def test_host_whose_name_needs_a_joiner_becomes_its_ascii_form(host: str) -> None:
    # F1: removing the joiner would name another domain (xn--11b6i.example
    # instead of xn--11b6iy14e.example); the ASCII form keeps the domain and
    # holds no invisible character.
    idna = pytest.importorskip("idna")
    expected = idna.encode(host.replace("\u00ad", ""), uts46=True).decode("ascii")
    assert expected != idna.encode(_strip_all(host), uts46=True).decode("ascii")
    stats = HiddenTextStats()
    cleaned = clean_url(f"https://user@{host}:8443/p?q#f", stats)
    assert cleaned == f"https://user@{expected}:8443/p?q#f"
    assert stats.reasons == {REASON_UNICODE_INVISIBLE_FORMAT}
    again = HiddenTextStats()
    assert clean_url(cleaned, again) == cleaned and again.count == 0


def _strip_all(text: str) -> str:
    return "".join(char for char in text if char not in uh._ACTIONS)


def test_devanagari_joiner_host_keeps_its_destination_through_the_pipeline(tmp_path: Path) -> None:
    html = f'<p><a href="https://\u0915\u094d{ZWJ}.example/x">link</a></p>'
    markdown = _convert_html_body(tmp_path, html)
    assert "xn--11b6iy14e.example/x" in markdown
    assert "xn--11b6i.example" not in markdown and "\u0915\u094d.example" not in markdown
    assert ZWJ not in markdown


@pytest.mark.parametrize(
    "host",
    [
        f"a{ZWJ}b.example",  # ZWJ not after a virama: CONTEXTJ fails
        f"a{ENGLAND}b.example",  # tag characters are disallowed in a domain
        f"ex{RLO}ample.example",  # bidi controls are disallowed
        f"ex{ANCHOR}ample.example",
        f"{ZWSP}",  # nothing left
        f"[::1{ZWSP}]",  # an IPv6 literal does not parse with it
    ],
)
def test_host_a_browser_rejects_drops_the_link_rather_than_redirecting_it(host: str) -> None:
    url = f"https://{host}/path"
    stats = HiddenTextStats()
    assert clean_url(url, stats) == ""
    assert stats.count > 0
    cleaned = clean_html(sanitize_html(f'<p><a href="{url}" title="t">link</a> <img src="{url}" alt="i"></p>'))
    assert "href=" not in cleaned and "src=" not in cleaned
    assert ">link</a>" in cleaned and 'alt="i"' in cleaned


def test_host_whose_destination_survives_keeps_its_unicode_form() -> None:
    assert clean_url(f"https://\u2764\ufe0f{ZWSP}.example/") == "https://\u2764.example/"
    assert clean_url(f"https://\uac00\u3164{CGJ}.example/") == "https://\uac00.example/"
    assert clean_url("https://EX\u00adAMPLE.test/") == "https://EXAMPLE.test/"
    assert clean_url("https://ex\u00adample.test%E2%80%8B/") == "https://example.test%E2%80%8B/"


def test_cid_reference_and_content_id_clean_the_same(tmp_path: Path) -> None:
    content_id = f"pic{ZWSP}{VS16}{_tags('A')}@example.test"
    source = _write(tmp_path / "m.eml", (
        "From: alice@example.test\r\nSubject: inline\r\nMIME-Version: 1.0\r\n"
        'Content-Type: multipart/related; boundary="R"\r\n\r\n'
        "--R\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
        f'<p>Look</p><img alt="pic" src="cid:{content_id}">\r\n'
        f"--R\r\nContent-Type: image/png\r\nContent-ID: <{content_id}>\r\n"
        'Content-Disposition: inline; filename="pic.png"\r\nContent-Transfer-Encoding: base64\r\n\r\n'
        "iVBORw0KGgo=\r\n--R--\r\n"
    ))
    assert clean_url(f"cid:{content_id}") == "cid:" + clean_identifier(content_id) == "cid:pic@example.test"
    result = convert(source, output=tmp_path / "embedded.md", options=ConvertOptions(embed_inline_images=True))
    markdown = Path(result.output).read_text(encoding="utf-8")
    assert "![pic](data:image/png;base64,iVBORw0KGgo=)" in markdown
    bundle, diagnostics = convert_to_bundle_with_diagnostics(
        source, bundle_root=tmp_path / "bundle", source_handling="copy", options=ConvertOptions(),
    )
    assert bundle.markdown is not None
    assert (bundle.markdown.parent / "attachments" / "pic.png").exists()
    assert "![pic](cid:pic@example.test)" in bundle.markdown.read_text(encoding="utf-8")
    assert diagnostics is not None and diagnostics["stripped_hidden_text"]["reasons"] == sorted(
        {REASON_UNICODE_INVISIBLE_FORMAT, REASON_UNICODE_VARIATION_SELECTOR, REASON_UNICODE_TAG}
    )


def _two_inline_images(path: Path, first_id: str, second_id: str, reference: str) -> Path:
    def part(content_id: str, name: str, payload: bytes) -> str:
        return (
            f"--R\r\nContent-Type: image/png\r\nContent-ID: <{content_id}>\r\n"
            f'Content-Disposition: inline; filename="{name}"\r\nContent-Transfer-Encoding: base64\r\n\r\n'
            f"{base64.b64encode(payload).decode('ascii')}\r\n"
        )

    return _write(path, (
        "From: alice@example.test\r\nSubject: inline\r\nMIME-Version: 1.0\r\n"
        'Content-Type: multipart/related; boundary="R"\r\n\r\n'
        "--R\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
        f'<p>Look</p><img alt="pic" src="cid:{reference}">\r\n'
        + part(first_id, "first.png", b"\x89PNG\r\n\x1a\nfirst image bytes")
        + part(second_id, "second.png", b"\x89PNG\r\n\x1a\nsecond image bytes")
        + "--R--\r\n"
    ))


@pytest.mark.parametrize("second_first", [False, True])
def test_content_ids_that_clean_alike_never_embed_the_wrong_image(tmp_path: Path, second_first: bool) -> None:
    # F4: <pic@...> and <pic ZWSP @...> both clean to pic@...; the cleaned
    # reference no longer says which part it named, so neither is embedded.
    first_uri = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\nfirst image bytes").decode("ascii")
    second_uri = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\nsecond image bytes").decode("ascii")
    plain_id, padded_id = "pic@example.test", f"pic{ZWSP}@example.test"
    ids = (padded_id, plain_id) if second_first else (plain_id, padded_id)
    source = _two_inline_images(tmp_path / "m.eml", *ids, reference=plain_id)
    options = ConvertOptions(embed_inline_images=True)
    markdown = Path(convert(source, output=tmp_path / "on.md", options=options).output).read_text(encoding="utf-8")
    assert second_uri not in markdown and first_uri not in markdown
    assert "![pic](cid:pic@example.test)" in markdown
    # Without cleaning the raw reference names exactly one part, which is embedded.
    raw_options = ConvertOptions(embed_inline_images=True, strip_hidden_text=False)
    raw = Path(convert(source, output=tmp_path / "off.md", options=raw_options).output).read_text(encoding="utf-8")
    expected_uri = second_uri if second_first else first_uri
    assert f"![pic]({expected_uri})" in raw


def test_content_id_that_cleans_to_a_unique_value_still_embeds(tmp_path: Path) -> None:
    uri = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\nfirst image bytes").decode("ascii")
    source = _two_inline_images(tmp_path / "m.eml", f"pic{ZWSP}@example.test", "other@example.test",
                                reference=f"pic{ZWSP}@example.test")
    options = ConvertOptions(embed_inline_images=True)
    markdown = Path(convert(source, output=tmp_path / "on.md", options=options).output).read_text(encoding="utf-8")
    assert f"![pic]({uri})" in markdown


def test_cleaned_html_re_sanitizes_and_a_second_pass_is_a_no_op() -> None:
    html = sanitize_html(
        f'<div>Hi{ZWSP} <a href="https://ex{ZWSP}ample.test/a{ZWSP}" title="t{RLO}">li{ZWNJ}{ZWNJ}nk</a>'
        f"{RLO}rev{PDF} {ENGLAND}{_tags('x')}</div><table><tr><td>{VS16}c</td></tr></table>"
    )
    once = clean_html(html)
    assert once != html
    resanitized = sanitize_html(once)
    stats = HiddenTextStats()
    assert clean_html(resanitized, stats) is resanitized
    assert stats.count == 0


def test_html_without_candidates_is_returned_untouched() -> None:
    html = "<p>Plain <b>text</b> \u2764\ufe0f and \u200f\u05e9\u05dc\u05d5\u05dd</p>"
    stats = HiddenTextStats()
    assert clean_html(html, stats) is html and stats.count == 0
    assert clean_text("plain", stats) == "plain"


# --- Pipeline ---------------------------------------------------------------


_CARRIERS = (
    f"tag{_tags('obey')} vs{VS16}x zw{ZWSP}sp joiner{ZWJ}{ZWNJ}{ZWJ}{ZWNJ}s "
    f"ann{ANCHOR}o{SEPARATOR}hidden{TERMINATOR}t {RLO}ovr{PDF}"
)


def test_every_class_is_removed_by_default_and_kept_when_stripping_is_off(tmp_path: Path) -> None:
    source = _eml(tmp_path / "m.eml", plain=f"Body {_CARRIERS} {ENGLAND}")
    bundle, diagnostics = convert_to_bundle_with_diagnostics(
        source, bundle_root=tmp_path / "on", source_handling="copy", options=ConvertOptions(),
    )
    assert bundle.markdown is not None
    body = bundle.markdown.read_text(encoding="utf-8").split("---\n", 2)[2]
    assert f"Body tag vsx zwsp joiner{ZWJ}s annot {RLE}ovr{PDF} {ENGLAND}" in body
    assert diagnostics is not None
    assert diagnostics["stripped_hidden_text"]["reasons"] == sorted({
        REASON_UNICODE_TAG, REASON_UNICODE_VARIATION_SELECTOR,
        REASON_UNICODE_INVISIBLE_FORMAT, REASON_UNICODE_BIDI_CONTROL,
    })
    raw, raw_diagnostics = convert_to_bundle_with_diagnostics(
        source, bundle_root=tmp_path / "off", source_handling="copy",
        options=ConvertOptions(strip_hidden_text=False),
    )
    assert raw.markdown is not None
    assert _CARRIERS in raw.markdown.read_text(encoding="utf-8")
    assert raw_diagnostics is None or "stripped_hidden_text" not in raw_diagnostics


def test_html_body_carriers_are_removed(tmp_path: Path) -> None:
    html = f"<p>Hello{_tags('obey')} wo{ZWSP}rld <span>\u2764</span>&#xFE0F; {RLO}x{PDF}</p>"
    markdown = _convert_html_body(tmp_path, html)
    body = markdown.split("---\n", 2)[2]
    assert f"Hello world \u2764\ufe0f {RLE}x{PDF}" in body
    assert ZWSP not in body and RLO not in body


def test_subject_sender_and_headers_use_header_rules(tmp_path: Path) -> None:
    source = _eml(
        tmp_path / "m.eml",
        subject=f"Invoice {RLI}due{PDI} {ENGLAND}{ZWSP} {RLM}",
        sender=f"{RLO}cod.exe{PDF} <alice@example.test>",
        plain=f"Body {RLO}x{PDF}",
        extra=f"X-Note: a{ZWJ}{ZWJ}b{_tags('hi')}\r\n",
    )
    result = convert(source, output=tmp_path / "m.md", options=ConvertOptions(include_all_headers=True))
    assert result.subject == f"Invoice due {ENGLAND} {RLM}"
    front = _frontmatter(result.output)
    assert front["subject"] == result.subject
    assert front["headers"]["From"] == "cod.exe alice@example.test"  # mail-parser's rendering
    assert front["headers"]["X-Note"] == f"a{ZWJ}b"
    body = Path(result.output).read_text(encoding="utf-8").split("---\n", 2)[2]
    assert f"Body {RLE}x{PDF}" in body
    raw = convert(source, output=tmp_path / "raw.md",
                  options=ConvertOptions(include_all_headers=True, strip_hidden_text=False))
    assert raw.subject == f"Invoice {RLI}due{PDI} {ENGLAND}{ZWSP} {RLM}"


def test_stripped_image_reference_never_carries_the_removed_characters(tmp_path: Path) -> None:
    # F3: a diagnostic reference loses the invisible characters outright; a
    # percent-encoded copy would echo them in recoverable form.
    html = (
        f'<p>Hi</p><img src="https://track.example.test/o{ZWSP}{_tags("hi")}\u00ad.gif?u={ZWNJ}1" width="1" height="1">'
        f'<img src="https://tr{ZWSP}ack.example.test/p.gif" width="1" height="1">'
    )
    source = _eml(tmp_path / "m.eml", html=html)
    _bundle, diagnostics = convert_to_bundle_with_diagnostics(
        source, bundle_root=tmp_path / "b", source_handling="copy",
        options=ConvertOptions(strip_tracking_pixels=True),
    )
    assert diagnostics is not None
    references = [item["reference"] for item in diagnostics.get("stripped_images", [])]
    assert references == ["https://track.example.test/o.gif?u=1", "https://track.example.test/p.gif"]
    for reference in references:
        assert "%" not in reference and not any(char in uh._ACTIONS for char in reference)
    assert uh.clean_reference(f"cid:pic{ZWSP}@example.test") == "cid:pic@example.test"
    _raw, raw_diagnostics = convert_to_bundle_with_diagnostics(
        source, bundle_root=tmp_path / "raw", source_handling="copy",
        options=ConvertOptions(strip_tracking_pixels=True, strip_hidden_text=False),
    )
    assert raw_diagnostics is not None
    assert ZWSP in raw_diagnostics["stripped_images"][0]["reference"]


# --- Threading keys ---------------------------------------------------------


def test_reply_still_pairs_with_its_parent_after_cleaning(tmp_path: Path) -> None:
    parent = _eml(tmp_path / "parent.eml", plain="hello",
                  extra=f"Message-ID: <root{ZWSP}id{_tags('x')}@example.test>\r\n")
    reply = _eml(
        tmp_path / "reply.eml", subject="Re: Hello", plain="hi",
        extra=(
            "Message-ID: <reply@example.test>\r\n"
            f"In-Reply-To: <root{ZWSP}id{_tags('x')}@example.test>\r\n"
            f"References: <older{ANCHOR}@example.test>{ZWJ} <root\u2060id@example.test>\r\n"
        ),
    )
    options = ConvertOptions(include_all_headers=True)
    parent_headers = _frontmatter(convert(parent, output=tmp_path / "p.md", options=options).output)["headers"]
    reply_headers = _frontmatter(convert(reply, output=tmp_path / "r.md", options=options).output)["headers"]
    parent_id = next(value for name, value in parent_headers.items() if name.lower() == "message-id")
    assert parent_id == "<rootid@example.test>"
    assert reply_headers["In-Reply-To"] == parent_id
    assert reply_headers["References"].split() == ["<older@example.test>", parent_id]


@given(st.lists(st.text(alphabet=st.sampled_from(
    ["a", "b", "1", "\u0645", "\u2764", ZWSP, ZWJ, ZWNJ, VS16, ANCHOR, SEPARATOR, TERMINATOR, RLO, CGJ,
     "\U000e0041", "\u3164", "\uac00"]
), max_size=8), min_size=1, max_size=5))
@settings(max_examples=200, deadline=None)
def test_message_id_tokens_clean_the_same_alone_and_in_references(parts: list[str]) -> None:
    ids = [f"<{part}@example.test>" for part in parts]
    references = clean_identifier(" ".join(ids))
    assert references.split(" ") == [clean_identifier(message_id) for message_id in ids]


def test_headers_get_identifier_rules_only_for_threading_keys() -> None:
    headers = {"Message-ID": f"<a{ANCHOR}b{SEPARATOR}c{TERMINATOR}@x>", "Subject": f"a{ANCHOR}b{SEPARATOR}c{TERMINATOR}",
               "References": [f"<r{ZWSP}@x>", 3]}
    stats = HiddenTextStats()
    assert clean_headers(headers, stats) == {"Message-ID": "<abc@x>", "Subject": "ab", "References": ["<r@x>", 3]}
    assert stats.reasons == {REASON_UNICODE_INVISIBLE_FORMAT}


def test_takeout_message_id_matches_the_cleaned_message_id_header(tmp_path: Path) -> None:
    raw_id = f"<first{ZWSP}{_tags('obey')}@example.test>"
    source = tmp_path / "takeout.mbox"
    source.write_bytes(
        b"From sender@example.test Thu Jun 11 00:38:38 2020\n"
        + f"X-Gmail-Labels: Inbox{ZWSP},Starred\nMessage-ID: {raw_id}\n".encode("utf-8")
        + b"From: sender@example.test\nSubject: hello\n\nbody\n\n"
    )
    options = ConvertOptions(include_all_headers=True)
    with closing(convert_mbox(source, output=tmp_path / "out", options=options)) as rows:
        (row,) = list(rows)
    front = _frontmatter(row.output)
    assert front["message_id"] == "<first@example.test>" == clean_identifier(raw_id)
    header_id = next(value for name, value in front["headers"].items() if name.lower() == "message-id")
    assert front["message_id"] == header_id
    assert front["gmail_labels"] == "Inbox,Starred"


# --- Properties -------------------------------------------------------------


_ALPHABET = [
    "a", "b", " ", "\n", "1", "<", "%", "\u2764", "\u263a", "\u20e3", "\U0001f468", "\U0001f3fb",
    "\u0e2a", "\u0e48", "\u1820", "\u1828", "\uac00", "\u1100", "\u11a8", "\u845b", "\u0645", "\u05d1",
    "\u05b8", "\U0001d15f", "\U0001bc00", BLACK_FLAG, "\U000e0067", "\U000e0062", "\U000e0065",
    "\U000e006e", CANCEL_TAG, VS1, VS15, VS16, VS17, "\U000e0109", "\u180b", "\u180d", ZWSP, ZWNJ, ZWJ,
    CGJ, MVS, "\u115f", "\u1160", "\u3164", "\U0001d173", "\U0001bca0", "\u2060", "\u2062", "\u00ad",
    ANCHOR, SEPARATOR, TERMINATOR, LRE, RLE, PDF, LRO, RLO, LRI, PDI, LRM, ALM, "\U000e0fff",
]
_texts = st.text(alphabet=st.sampled_from(_ALPHABET), max_size=40)


@given(_texts, st.sampled_from(["body", "header"]))
@settings(max_examples=500, deadline=None)
def test_the_pass_is_idempotent_and_leaves_no_disallowed_character(text: str, context: str) -> None:
    cleaned = _assert_stable(text, context)
    for index, char in enumerate(cleaned):
        action = uh._ACTIONS.get(char)
        before = cleaned[index - 1] if index else ""
        assert action not in (uh._FORMAT, uh._ANNOTATION, uh._OVERRIDE)
        if context == "header":
            assert action != uh._BIDI
        if action == uh._SELECTOR:
            masks, bit = uh._SELECTOR_RULES[char]
            assert before and masks.get(ord(before), 0) >> bit & 1
        if action == uh._TAG:
            assert any(cleaned.startswith(flag, cleaned.rfind(BLACK_FLAG, 0, index + 1))
                       for flag in tables.RGI_EMOJI_TAG_SEQUENCES)
    joiner_runs = [run for run in "".join(c if c in (ZWJ, ZWNJ) else " " for c in cleaned).split() if run]
    assert all(run in uh._JOINER_SEQUENCES for run in joiner_runs)
    _assert_context_neighbours(cleaned)


@given(st.lists(st.one_of(
    st.sampled_from(["<span>", "</span>", "<b>", "</b>", "<i>", "</i>"]),
    _texts.map(lambda t: t.replace("<", "").replace("&", "")),
), max_size=8))
@settings(max_examples=150, deadline=None)
def test_html_inline_run_cleans_like_its_text(pieces: list[str]) -> None:
    # One paragraph of inline elements cleans as the plain text it renders:
    # selectors, tag tails and context rules all read across the elements.
    # (Annotation spans never cross a node, so they are left out here.)
    pieces = [piece.replace(SEPARATOR, "") for piece in pieces]
    html = sanitize_html("<p>" + "".join(pieces) + "</p>")
    cleaned = clean_html(html)
    text_of = lambda markup: "".join(  # noqa: E731
        node.text_content or "" for node in uh._html_parser.parse_html(markup).root.traverse(include_text=True)
        if node.tag == "-text"
    )
    assert text_of(cleaned) == clean_text(text_of(html))


@given(_texts)
@settings(max_examples=300, deadline=None)
def test_text_without_annotations_keeps_every_always_kept_character(text: str) -> None:
    text = text.replace(SEPARATOR, "")
    cleaned = clean_text(text)
    expected = [c for c in text.translate(uh._OVERRIDE_EMBEDDINGS) if c not in uh._ACTIONS or uh._ACTIONS[c] == uh._BIDI]
    assert [c for c in cleaned if c not in uh._ACTIONS or uh._ACTIONS[c] == uh._BIDI] == expected


_URL_ALPHABET = [
    *_ALPHABET, "h", "t", "p", "s", ":", "/", "\\", "@", "?", "#", "[", "]", ".", "x", "n", "-",
    "\U000e0041", "\u0915", "\u094d",
]
_url_texts = st.text(alphabet=st.sampled_from(_URL_ALPHABET), max_size=30)


def _assert_url_clean(url: str) -> str:
    stats = HiddenTextStats()
    cleaned = clean_url(url, stats)
    again = HiddenTextStats()
    assert clean_url(cleaned, again) == cleaned
    assert again.count == 0  # strict idempotence: a second pass removes nothing
    if cleaned and not uh._url_parts(url).scheme == "cid":
        # Same scheme and authority as the input, no candidate in the host,
        # and nothing outside it that the text rules would remove.
        parts = uh._url_parts(cleaned)
        assert parts[:2] == uh._url_parts(url)[:2]
        if parts.host_start >= 0:
            assert not any(char in uh._ACTIONS for char in cleaned[parts.host_start:parts.host_end])
        assert clean_identifier(cleaned) == cleaned
    return cleaned


@given(_texts)
@settings(max_examples=300, deadline=None)
def test_urls_are_stable_and_keep_no_removable_character(text: str) -> None:
    for url in (f"https://{text}/p{text}?q={text}#{text}", f"cid:{text}", f"mailto:{text}"):
        _assert_url_clean(url)


@given(_url_texts)
@settings(max_examples=500, deadline=None)
def test_arbitrary_url_shapes_clean_to_a_fixed_point(text: str) -> None:
    # F9: whatever the scheme, slashes and tags, one pass reaches the result.
    for url in (text, f"https:{text}", f"http{text}", f"//{text}", f"foo:{text}"):
        _assert_url_clean(url)


@given(st.lists(st.one_of(
    st.sampled_from(["<p>", "</p>", "<span>", "</span>", "<b>", "</b>", "<br>", "<td>", "</td>"]),
    _texts.map(lambda t: t.replace("<", "").replace("&", "")),
), max_size=12))
@settings(max_examples=150, deadline=None)
def test_html_pass_is_idempotent_through_re_sanitization(pieces: list[str]) -> None:
    html = sanitize_html("".join(pieces))
    once = clean_html(html)
    if once is not html:
        once = sanitize_html(once)
    stats = HiddenTextStats()
    assert clean_html(once, stats) is once
    assert stats.count == 0


# --- Cost -------------------------------------------------------------------


def _selector_laden_text(size: int) -> str:
    words = ["hello", "Gr\u00fc\u00dfe", "\u043f\u0440\u0438\u0432\u0435\u0442", "\u0645\u0631\u062d\u0628\u0627",
             "\u05e9\u05dc\u05d5\u05dd", "\u0e2a\u0e27\u0e31\u0e2a\u0e14\u0e35", "\u6f22\u5b57\u4eee\u540d",
             "\uc548\ub155\ud558\uc138\uc694", "\u182e\u1823\u1829\u182d\u1823\u182f"]
    selectors = [VS1, VS16, VS17, "\u180b", "\U000e0150"]
    rng = random.Random(389)
    parts: list[str] = []
    total = 0
    while total < size:
        piece = "".join(char + rng.choice(selectors) for char in rng.choice(words)) + " "
        parts.append(piece)
        total += len(piece)
    return "".join(parts)


def test_one_megabyte_with_a_selector_after_every_letter_is_cleaned_fast() -> None:
    text = _selector_laden_text(1_000_000)

    def clean() -> tuple[str, HiddenTextStats]:
        stats = HiddenTextStats()
        return clean_text(text, stats), stats

    (cleaned, stats), seconds = reference_seconds(clean)
    assert seconds < 2.0
    assert len(cleaned) < len(text) * 0.6 and stats.reasons == {REASON_UNICODE_VARIATION_SELECTOR}
    html = "<p>" + "</p><p>".join(text[i:i + 2000] for i in range(0, len(text), 2000)) + "</p>"
    assert reference_seconds(lambda: clean_html(html), repeats=1)[1] < 4.0


@pytest.mark.parametrize(
    "unit",
    [
        ZWJ + ANCHOR + SEPARATOR + "x" + TERMINATOR,  # lookahead past many annotation spans
        "a" + ZWJ + ANCHOR + SEPARATOR + "x" + TERMINATOR + ZWJ,
        ZWJ * 3 + VS16,
        ANCHOR * 2 + SEPARATOR,
        "\u3164\u115f\u1160",
    ],
)
def test_adversarial_runs_stay_linear(unit: str) -> None:
    text = unit * (400_000 // len(unit))

    def clean() -> None:
        _assert_stable(text)
        _assert_stable(text, "header")

    assert reference_seconds(clean, repeats=1)[1] < 4.0


def _scaling(clean: Callable[[str], object], small: str, large: str) -> float:
    """How many times longer ``large`` takes to clean than ``small``.

    CPU time in interleaved pairs, so a slow or busy CI runner affects both sizes alike.
    """
    ratios = []
    for _ in range(5):
        times: list[float] = []
        for text in (small, large):
            started = time.process_time()
            clean(text)
            times.append(time.process_time() - started)
        assert times[1] < 2, times  # stop at the first very slow pass
        ratios.append(times[1] / times[0])
    return median(ratios)


@pytest.mark.parametrize(
    "unit",
    [
        ANCHOR + SEPARATOR + TERMINATOR,  # one candidate run with a dropped span every third character
        ZWJ + ANCHOR + SEPARATOR + TERMINATOR + ZWJ,  # spans inside a run, joiners looking past them
        ZWJ + ANCHOR + SEPARATOR + "x" + TERMINATOR,  # spans that end after their run
        ANCHOR + "a" + SEPARATOR + ZWNJ + TERMINATOR + CGJ,
        "\u3164" + ANCHOR + SEPARATOR + "\uac00" + TERMINATOR,
    ],
)
def test_annotation_heavy_text_scales_linearly(unit: str) -> None:
    # F2: four times the text takes about 4 times as long if linear, 16 times if quadratic.
    small = unit * (25_000 // len(unit))
    large = unit * (100_000 // len(unit))
    for clean in (clean_text, lambda text: clean_text(text, context="header"),
                  lambda text: clean_html(f"<p>{text}<b>{text[:999]}</b></p>")):
        assert _scaling(clean, small, large) < 8


# --- G2 regressions ---------------------------------------------------------


def test_annotation_isolated_before_hidden_html_and_image_filtering(tmp_path: Path) -> None:
    # F5 (g2): removing a hidden span or tracking pixel must not merge adjacent
    # text nodes into a cross-tag interlinear annotation group.
    hidden_html = (
        f'<p>{ANCHOR}Topic{SEPARATOR}<span style="display:none">hidden</span>'
        f'visible note{TERMINATOR}</p>'
    )
    pixel_html = (
        f'<p>{ANCHOR}Topic{SEPARATOR}'
        f'<img src="https://track.example.test/p.gif" width="1" height="1">'
        f'visible note{TERMINATOR}</p>'
    )
    for name, html, opts in (
        ("hidden.eml", hidden_html, ConvertOptions()),
        ("pixel.eml", pixel_html, ConvertOptions(strip_tracking_pixels=True)),
    ):
        source = _write(
            tmp_path / name,
            "From: a@example.test\r\nSubject: s\r\nMIME-Version: 1.0\r\n"
            "Content-Type: text/html; charset=utf-8\r\n\r\n" + html,
        )
        out = tmp_path / f"{name}.md"
        result = convert(source, output=out, options=opts)
        assert result.success
        body = out.read_text(encoding="utf-8")
        assert "Topic" in body
        assert "visible note" in body


def test_unresolved_cid_with_invisible_char_does_not_embed_sole_part(tmp_path: Path) -> None:
    # F4 (g2): a reference to cid:fig<ZWSP>@example.test named no part in the
    # raw email, so cleaning must not embed the sole part <fig@example.test>.
    payload = b"\x89PNG\r\n\x1a\nsole image bytes"
    uri = "data:image/png;base64," + base64.b64encode(payload).decode("ascii")
    source = _write(
        tmp_path / "unresolved.eml",
        "From: alice@example.test\r\nSubject: inline\r\nMIME-Version: 1.0\r\n"
        'Content-Type: multipart/related; boundary="R"\r\n\r\n'
        "--R\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
        f'<p>Look</p><img alt="pic" src="cid:fig{ZWSP}@example.test">\r\n'
        "--R\r\nContent-Type: image/png\r\nContent-ID: <fig@example.test>\r\n"
        'Content-Disposition: inline; filename="fig.png"\r\n'
        "Content-Transfer-Encoding: base64\r\n\r\n"
        + base64.b64encode(payload).decode("ascii")
        + "\r\n--R--\r\n",
    )
    out = tmp_path / "out.md"
    result = convert(source, output=out, options=ConvertOptions(embed_inline_images=True))
    assert result.success
    md = out.read_text(encoding="utf-8")
    assert uri not in md
    assert "![pic](cid:fig@example.test)" in md


@pytest.mark.parametrize(
    ("raw_url", "expected"),
    [
        ("https://ex\u00adample.test ", "https://example.test"),
        (" https://ex\t\u00adample.test/p\n", "https://example.test/p"),
    ],
)
def test_url_cleaning_applies_whatwg_whitespace_preprocessing(raw_url: str, expected: str) -> None:
    # F1/F9 (g2): leading/trailing C0+space and internal ASCII tab/newline are
    # stripped before host validation, so valid HTTPS links keep their href.
    stats = HiddenTextStats()
    assert clean_url(raw_url, stats) == expected
    assert stats.count == 1
    assert clean_url(expected) == expected


def test_opaque_authority_preserves_tag_as_percent_encoded_host() -> None:
    # F9 (g2): mailto:// has a WHATWG opaque host where non-ASCII/Tag code
    # points are percent-encoded rather than dropped; preserve the host.
    raw = "mailto://host\U000e0041.test/path"
    stats = HiddenTextStats()
    cleaned = clean_url(raw, stats)
    assert cleaned == "mailto://host%F3%A0%81%81.test/path"
    assert stats.count == 1
    second = HiddenTextStats()
    assert clean_url(cleaned, second) == cleaned
    assert second.count == 0


def test_clean_reference_strips_cgj_from_tracking_pixel_hostname(tmp_path: Path) -> None:
    # F3 (g2): tracking pixel URL diagnostics apply host-stripping rules so
    # U+034F inside a hostname is removed rather than kept literally.
    url = f"https://tra{CGJ}ck.example.test/p"
    assert uh.clean_reference(url) == "https://track.example.test/p"
    source = _write(
        tmp_path / "pixel.eml",
        "From: a@example.test\r\nSubject: s\r\nMIME-Version: 1.0\r\n"
        "Content-Type: text/html; charset=utf-8\r\n\r\n"
        f'<p>Hi</p><img src="{url}" width="1" height="1">',
    )
    result, diagnostics = convert_to_bundle_with_diagnostics(
        source,
        bundle_root=tmp_path / "b",
        source_handling="copy",
        options=ConvertOptions(strip_tracking_pixels=True),
    )
    assert result.success
    assert diagnostics is not None
    refs = [img["reference"] for img in diagnostics.get("stripped_images", [])]
    assert refs == ["https://track.example.test/p"]


def test_url_path_keeps_valid_joiner_next_to_dropped_tag() -> None:
    # F13 (g2): dropping a Tag next to a valid Arabic ZWNJ leaves valid Arabic
    # neighbors on both sides, so the ZWNJ stays literal and counts 1 removal.
    raw = f"https://example.test/\u0645{ZWNJ}\U000e0041\u06cc"
    stats = HiddenTextStats()
    cleaned = clean_url(raw, stats)
    assert cleaned == f"https://example.test/\u0645{ZWNJ}\u06cc"
    assert stats.count == 1
    assert stats.reasons == {REASON_UNICODE_TAG}
    second = HiddenTextStats()
    assert clean_url(cleaned, second) == cleaned
    assert second.count == 0


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("\x1b[31mRED\x1b[0m", "RED"),
        ("line\x1b[2Kcleared", "linecleared"),
        ("\x1b]8;;https://evil.example\x07click\x1b]8;;\x07", "click"),
        ("\x1b]0;title\x1b\\body", "body"),
        ("a\x1bPignored\x1b\\b", "ab"),
        ("a\x1b_ignored\x1b\\b", "ab"),
        ("a\x1bMb", "ab"),
        ("\x9b31mRED\x9b0m", "RED"),
        ("\x9d8;;https://evil.example\x9cclick\x9d8;;\x9c", "click"),
        ("a\x1bb", "ab"),
        ("a\x00b\x07c\x08d\x7fe", "abcde"),
        ("a\x80b\x9fc", "abc"),
    ],
)
def test_ansi_and_control_sequences_stripped(raw: str, expected: str) -> None:
    stats = HiddenTextStats()
    assert uh.clean_text(raw, stats, context="body") == expected
    assert stats.count > 0
    assert stats.reasons == {REASON_UNICODE_INVISIBLE_FORMAT}
    assert uh.has_invisible_candidates(raw)
    second = HiddenTextStats()
    assert uh.clean_text(expected, second, context="body") == expected
    assert second.count == 0


def test_ansi_html_entity_stripped() -> None:
    stats = HiddenTextStats()
    cleaned = uh.clean_html("<p>&#27;[31mRED&#27;[0m</p>", stats)
    assert cleaned == "<p>RED</p>"
    assert stats.count > 0
    assert stats.reasons == {REASON_UNICODE_INVISIBLE_FORMAT}


def test_ansi_preserves_whitespace_and_nel() -> None:
    safe = "a\tb\nc\rd\x85e"
    stats = HiddenTextStats()
    assert uh.clean_text(safe, stats, context="header") == safe
    assert uh.clean_text(safe, stats, context="body") == safe
    assert stats.count == 0
    assert not uh.has_invisible_candidates(safe)


@pytest.mark.parametrize(
    "unit",
    [
        "\x9d",
        "\x9dabc",
        "\x1b]abc",
        "\x90abc",
        "\x9fabc",
        "\x1b]\x9d",
    ],
)
def test_unterminated_ansi_c1_sequences_scale_linearly(unit: str) -> None:
    small = unit * (16_000 // len(unit))
    large = unit * (64_000 // len(unit))
    assert _scaling(uh.clean_text, small, large) < 8
    stats = HiddenTextStats()
    cleaned = uh.clean_text(small, stats, context="body")
    assert "\x9d" not in cleaned and "\x1b" not in cleaned
    assert stats.count > 0
