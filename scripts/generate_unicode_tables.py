"""Generate ``src/dead_letter/core/_unicode_tables.py`` from pinned Unicode data.

The invisible-text pass (``core/_unicode_hidden.py``) never derives character
properties from Python's ``unicodedata`` (Unicode 15.0 on Python 3.12, 16.0 on
3.14). Every set it needs comes from the Unicode 18.0.0 character database,
the Emoji 18.0 data files and the Ideographic Variation Database 2026-08-03,
generated here into a checked-in module.

Usage::

    python scripts/generate_unicode_tables.py --data-dir DIR           # write the module
    python scripts/generate_unicode_tables.py --data-dir DIR --check   # exit 0 iff up to date
    python scripts/generate_unicode_tables.py --download DIR           # fetch the pinned files

``--download`` is the only option that uses the network. Every input file must
match the SHA-256 pinned in ``SOURCES``; a different release is an error, not
a silent table change. Canonical locations:

    https://www.unicode.org/Public/18.0.0/ucd/UnicodeData.txt
    https://www.unicode.org/Public/18.0.0/ucd/ArabicShaping.txt
    https://www.unicode.org/Public/18.0.0/ucd/Scripts.txt
    https://www.unicode.org/Public/18.0.0/ucd/PropList.txt
    https://www.unicode.org/Public/18.0.0/ucd/DerivedCoreProperties.txt
    https://www.unicode.org/Public/18.0.0/ucd/StandardizedVariants.txt
    https://www.unicode.org/Public/18.0.0/ucd/emoji/emoji-data.txt
    https://www.unicode.org/Public/18.0.0/ucd/emoji/emoji-variation-sequences.txt
    https://www.unicode.org/Public/18.0.0/emoji/emoji-sequences.txt
    https://www.unicode.org/ivd/data/2026-08-03/IVD_Sequences.txt
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import urllib.request
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "src" / "dead_letter" / "core" / "_unicode_tables.py"

UNICODE_VERSION = "18.0.0"
EMOJI_VERSION = "18.0"
IVD_VERSION = "2026-08-03"

_UCD = f"https://www.unicode.org/Public/{UNICODE_VERSION}"
# file name -> (canonical URL, SHA-256 of that release's file)
SOURCES: dict[str, tuple[str, str]] = {
    "ArabicShaping.txt": (
        f"{_UCD}/ucd/ArabicShaping.txt",
        "8ccde4ebd070500a68e8bcb9d5514522fb0bebe57b9ebad3ff925b8e1e669f83",
    ),
    "DerivedCoreProperties.txt": (
        f"{_UCD}/ucd/DerivedCoreProperties.txt",
        "09c928886a178fcafd93c29e4bd59073a058e5a100b716d425cb563ab50f68c9",
    ),
    "emoji-data.txt": (
        f"{_UCD}/ucd/emoji/emoji-data.txt",
        "80d00f8e616a0ef27fd6b8de3b758c06383b5d917e2977709578e68baf733bf1",
    ),
    "emoji-sequences.txt": (
        f"{_UCD}/emoji/emoji-sequences.txt",
        "1823dce71f3dd9cb0ad1976797baee4ffbdc1909756f43af8ce4c57f732843a4",
    ),
    "emoji-variation-sequences.txt": (
        f"{_UCD}/ucd/emoji/emoji-variation-sequences.txt",
        "ff1707564aa1f1b2fcf4ec92d609d4cb26940bc0d4dcf07f5328ad6879e84da3",
    ),
    "IVD_Sequences.txt": (
        f"https://www.unicode.org/ivd/data/{IVD_VERSION}/IVD_Sequences.txt",
        "2b466659c2bfde1c52e60bd9fc883ab14dfa5c583df024b80352420265d2cd87",
    ),
    "PropList.txt": (
        f"{_UCD}/ucd/PropList.txt",
        "f438f532e8737bb8a2702126cdf9c4af5e357c58c7acf9d9eb2fc7c1a1d955d6",
    ),
    "Scripts.txt": (
        f"{_UCD}/ucd/Scripts.txt",
        "0071fd81b6aeae25f6e8bce8efec3066a6476a91b49bdb2f52dc76e817862a6a",
    ),
    "StandardizedVariants.txt": (
        f"{_UCD}/ucd/StandardizedVariants.txt",
        "c7ae634a7e2bb0932258548a1e81df984fbb38e30cecf4269391d6a4f94581ac",
    ),
    "UnicodeData.txt": (
        f"{_UCD}/ucd/UnicodeData.txt",
        "0736451de439ae7baf1425136617da495e09ee5afbe6e394374db7009ea08950",
    ),
}

MAX_CODE_POINT = 0x10FFFF

# Property flag bits, mirrored in the generated module.
LETTER_OR_MARK = 0x01
EMOJI = 0x02
SOUTHEAST_ASIAN = 0x04
MONGOLIAN_LETTER = 0x08
HANGUL = 0x10
MUSICAL_SYMBOL = 0x20
DUPLOYAN = 0x40
VIRAMA = 0x80
DUAL_JOINING = 0x100

SOUTHEAST_ASIAN_SCRIPTS = frozenset({"Thai", "Lao", "Khmer", "Myanmar"})
MUSICAL_SYMBOLS_BLOCK = (0x1D100, 0x1D1FF)
MUSICAL_FORMAT_CONTROLS = (0x1D173, 0x1D17A)
DUPLOYAN_BLOCK = (0x1BC00, 0x1BC9F)
TAG_BLOCK = (0xE0000, 0xE007F)
# Selector bit layout of STANDARDIZED_VARIANTS masks.
MONGOLIAN_SELECTORS = (0x180B, 0x180C, 0x180D, 0x180F)
EXPECTED_HANGUL_FILLERS = (0x115F, 0x1160, 0x3164, 0xFFA0)
EXPECTED_VARIATION_SELECTORS = ((0x180B, 0x180D), (0x180F, 0x180F), (0xFE00, 0xFE0F), (0xE0100, 0xE01EF))
IVD_SELECTOR_BASE = 0xE0100


class DataError(Exception):
    """An input file is missing, not the pinned release, or has unexpected content."""


def _read(data_dir: Path, name: str) -> str:
    path = data_dir / name
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise DataError(f"cannot read {path}: {exc.strerror or exc}") from None
    digest = hashlib.sha256(raw).hexdigest()
    expected = SOURCES[name][1]
    if digest != expected:
        raise DataError(
            f"{name}: SHA-256 {digest} does not match the pinned Unicode {UNICODE_VERSION} / "
            f"IVD {IVD_VERSION} file ({expected})"
        )
    return raw.decode("utf-8")


def _rows(text: str) -> Iterator[list[str]]:
    """Semicolon-separated fields of each data line, comments removed."""
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            yield [field.strip() for field in line.split(";")]


def _code_range(field: str) -> range:
    first, _, last = field.partition("..")
    return range(int(first, 16), int(last or first, 16) + 1)


def _property(text: str, name: str) -> set[int]:
    points: set[int] = set()
    for fields in _rows(text):
        if len(fields) >= 2 and fields[1] == name:
            points.update(_code_range(fields[0]))
    if not points:
        raise DataError(f"property {name} not found")
    return points


def _general_categories(text: str) -> dict[int, str]:
    categories: dict[int, str] = {}
    first: int | None = None
    for fields in _rows(text):
        point, name, category = int(fields[0], 16), fields[1], fields[2]
        if name.endswith(", First>"):
            first = point
            continue
        if name.endswith(", Last>"):
            if first is None:
                raise DataError(f"UnicodeData.txt: range end {fields[0]} without a start")
            for code in range(first, point + 1):
                categories[code] = category
            first = None
            continue
        categories[point] = category
    return categories


def _viramas(text: str) -> set[int]:
    """Canonical_Combining_Class 9 (Virama), UnicodeData.txt field 3."""
    points = {int(fields[0], 16) for fields in _rows(text) if fields[3] == "9"}
    if not points:
        raise DataError("UnicodeData.txt: no code point with combining class 9")
    return points


def _dual_joining(text: str) -> set[int]:
    """Joining_Type D (ArabicShaping.txt field 2)."""
    points = {int(fields[0], 16) for fields in _rows(text) if fields[2] == "D"}
    if not points:
        raise DataError("ArabicShaping.txt: no dual-joining code point")
    return points


def _scripts(text: str) -> dict[int, str]:
    scripts: dict[int, str] = {}
    for fields in _rows(text):
        for code in _code_range(fields[0]):
            scripts[code] = fields[1]
    return scripts


def _sequences(text: str) -> Iterator[tuple[list[int], list[str]]]:
    for fields in _rows(text):
        yield [int(part, 16) for part in fields[0].split()], fields[1:]


def _ranges(points: set[int]) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    for point in sorted(points):
        if ranges and ranges[-1][1] == point - 1:
            ranges[-1] = (ranges[-1][0], point)
        else:
            ranges.append((point, point))
    return ranges


@dataclass(frozen=True)
class Tables:
    starts: list[int]
    flags: list[int]
    default_ignorable: list[tuple[int, int]]
    unassigned_ignorable: list[tuple[int, int]]
    hangul_fillers: tuple[int, ...]
    selectors: list[tuple[int, int]]
    emoji_bases: list[int]
    standardized: dict[int, int]
    standardized_count: int
    ivd: dict[int, int]
    ivd_rows: int
    ivd_pairs: int
    tag_sequences: list[tuple[str, str]]


def build_tables(data_dir: Path) -> Tables:
    """Every table the generated module holds, checked against the expected shapes."""
    unicode_data = _read(data_dir, "UnicodeData.txt")
    categories = _general_categories(unicode_data)
    viramas = _viramas(unicode_data)
    dual_joining = _dual_joining(_read(data_dir, "ArabicShaping.txt"))
    scripts = _scripts(_read(data_dir, "Scripts.txt"))
    emoji = _property(_read(data_dir, "emoji-data.txt"), "Emoji")
    ignorable = _property(_read(data_dir, "DerivedCoreProperties.txt"), "Default_Ignorable_Code_Point")
    selectors = _property(_read(data_dir, "PropList.txt"), "Variation_Selector")

    if _ranges(selectors) != list(EXPECTED_VARIATION_SELECTORS):
        raise DataError(f"Variation_Selector ranges changed: {_ranges(selectors)}")
    fillers = tuple(sorted(p for p in ignorable if scripts.get(p) == "Hangul"))
    if fillers != EXPECTED_HANGUL_FILLERS:
        raise DataError(f"Default_Ignorable Hangul characters changed: {fillers}")

    flags = [0] * (MAX_CODE_POINT + 1)
    for point, category in categories.items():
        if category[0] in "LM":
            flags[point] |= LETTER_OR_MARK
            script = scripts.get(point)
            if script in SOUTHEAST_ASIAN_SCRIPTS:
                flags[point] |= SOUTHEAST_ASIAN
            elif script == "Mongolian" and category[0] == "L":
                flags[point] |= MONGOLIAN_LETTER
        if MUSICAL_SYMBOLS_BLOCK[0] <= point <= MUSICAL_SYMBOLS_BLOCK[1] and not (
            MUSICAL_FORMAT_CONTROLS[0] <= point <= MUSICAL_FORMAT_CONTROLS[1]
        ):
            flags[point] |= MUSICAL_SYMBOL
        if DUPLOYAN_BLOCK[0] <= point <= DUPLOYAN_BLOCK[1]:
            flags[point] |= DUPLOYAN
    for point in emoji:
        flags[point] |= EMOJI
    for point in viramas:
        flags[point] |= VIRAMA
    for point in dual_joining:
        if categories.get(point, "")[:1] == "L":
            flags[point] |= DUAL_JOINING
    for point, script in scripts.items():
        if script == "Hangul" and point not in fillers:
            flags[point] |= HANGUL
    starts: list[int] = []
    run_flags: list[int] = []
    for point in range(MAX_CODE_POINT + 1):
        if not run_flags or flags[point] != run_flags[-1]:
            starts.append(point)
            run_flags.append(flags[point])

    unassigned_ignorable = {
        p for p in ignorable if p not in categories and not TAG_BLOCK[0] <= p <= TAG_BLOCK[1]
    }

    emoji_bases: dict[int, set[int]] = defaultdict(set)
    for points, _fields in _sequences(_read(data_dir, "emoji-variation-sequences.txt")):
        base, selector = points
        emoji_bases[selector].add(base)
    if set(emoji_bases) != {0xFE0E, 0xFE0F} or emoji_bases[0xFE0E] != emoji_bases[0xFE0F]:
        raise DataError("emoji-variation-sequences.txt: expected one base set for both U+FE0E and U+FE0F")

    standardized: dict[int, int] = defaultdict(int)
    standardized_count = 0
    for points, _fields in _sequences(_read(data_dir, "StandardizedVariants.txt")):
        base, selector = points
        if 0xFE00 <= selector <= 0xFE0D:
            bit = selector - 0xFE00
        elif selector in MONGOLIAN_SELECTORS:
            bit = 16 + MONGOLIAN_SELECTORS.index(selector)
        else:
            raise DataError(f"StandardizedVariants.txt: unexpected selector U+{selector:04X}")
        standardized[base] |= 1 << bit
        standardized_count += 1

    ivd: dict[int, int] = defaultdict(int)
    ivd_rows = 0
    ivd_pairs: set[tuple[int, int]] = set()
    for points, _fields in _sequences(_read(data_dir, "IVD_Sequences.txt")):
        base, selector = points
        if not 0xE0100 <= selector <= 0xE01EF:
            raise DataError(f"IVD_Sequences.txt: selector U+{selector:04X} outside U+E0100..U+E01EF")
        ivd[base] |= 1 << (selector - IVD_SELECTOR_BASE)
        ivd_rows += 1
        ivd_pairs.add((base, selector))

    tag_sequences: list[tuple[str, str]] = []
    for fields in _rows(_read(data_dir, "emoji-sequences.txt")):
        # Other types also list code point ranges ("231A..231B"); only tag sequences are read.
        if fields[1] == "RGI_Emoji_Tag_Sequence":
            points = [int(part, 16) for part in fields[0].split()]
            tag_sequences.append(("".join(map(chr, points)), fields[2]))
    names = sorted(name for _seq, name in tag_sequences)
    if names != ["flag: England", "flag: Scotland", "flag: Wales"]:
        raise DataError(f"emoji-sequences.txt: RGI_Emoji_Tag_Sequence entries changed: {names}")

    return Tables(
        starts=starts,
        flags=run_flags,
        default_ignorable=_ranges(ignorable),
        unassigned_ignorable=_ranges(unassigned_ignorable),
        hangul_fillers=fillers,
        selectors=_ranges(selectors),
        emoji_bases=sorted(emoji_bases[0xFE0F]),
        standardized=dict(sorted(standardized.items())),
        standardized_count=standardized_count,
        ivd=dict(sorted(ivd.items())),
        ivd_rows=ivd_rows,
        ivd_pairs=len(ivd_pairs),
        tag_sequences=sorted(tag_sequences, key=lambda item: item[1]),
    )


def _wrap(items: list[str], indent: str = "    ", width: int = 99) -> str:
    lines: list[str] = []
    line = indent
    for item in items:
        if len(line) + len(item) + 1 > width and line.strip():
            lines.append(line.rstrip())
            line = indent
        line += item + ","
    if line.strip():
        lines.append(line.rstrip())
    return "\n".join(lines)


def _escaped(text: str) -> str:
    return '"' + "".join(f"\\U{ord(char):08x}" for char in text) + '"'


def _range_tuple(ranges: list[tuple[int, int]]) -> str:
    return "(\n" + _wrap([f"(0x{a:04X}, 0x{b:04X})" for a, b in ranges]) + "\n)"


def render(tables: Tables) -> str:
    ivd = tables.ivd
    ivd_bases = list(ivd)
    ivd_deltas = [ivd_bases[0]] + [b - a for a, b in zip(ivd_bases, ivd_bases[1:])]
    hashes = "\n".join(f'    "{name}": "{SOURCES[name][1]}",' for name in sorted(SOURCES))
    sequences = "\n".join(f"    {_escaped(seq)},  # {name}" for seq, name in tables.tag_sequences)
    fillers = ", ".join(f"0x{point:04X}" for point in tables.hangul_fillers)
    return f'''"""Unicode {UNICODE_VERSION}, Emoji {EMOJI_VERSION} and IVD {IVD_VERSION} tables for the invisible-text pass.

Generated by ``scripts/generate_unicode_tables.py`` from the data files pinned
in ``SOURCE_SHA256``; do not edit by hand. Regenerate with
``python scripts/generate_unicode_tables.py --data-dir DIR`` and check
freshness with ``--check``.
"""

UNICODE_VERSION = "{UNICODE_VERSION}"
EMOJI_VERSION = "{EMOJI_VERSION}"
IVD_VERSION = "{IVD_VERSION}"

SOURCE_SHA256 = {{
{hashes}
}}

# Property flags. PROPERTY_FLAGS[i] holds for code points PROPERTY_STARTS[i]
# up to, not including, PROPERTY_STARTS[i + 1] (the last run ends at U+10FFFF).
LETTER_OR_MARK = 0x{LETTER_OR_MARK:02X}  # General_Category L* or M* (UnicodeData.txt)
EMOJI = 0x{EMOJI:02X}  # Emoji=Yes (emoji-data.txt)
SOUTHEAST_ASIAN = 0x{SOUTHEAST_ASIAN:02X}  # L* or M* with Script Thai, Lao, Khmer or Myanmar
MONGOLIAN_LETTER = 0x{MONGOLIAN_LETTER:02X}  # L* with Script Mongolian
HANGUL = 0x{HANGUL:02X}  # Script Hangul, the Default_Ignorable fillers excluded
MUSICAL_SYMBOL = 0x{MUSICAL_SYMBOL:02X}  # assigned in U+1D100..U+1D1FF except U+1D173..U+1D17A
DUPLOYAN = 0x{DUPLOYAN:02X}  # assigned in U+1BC00..U+1BC9F
VIRAMA = 0x{VIRAMA:02X}  # Canonical_Combining_Class 9 (UnicodeData.txt)
DUAL_JOINING = 0x{DUAL_JOINING:03X}  # L* with Joining_Type D (ArabicShaping.txt)

PROPERTY_STARTS = (
{_wrap([f"0x{start:X}" for start in tables.starts])}
)
PROPERTY_FLAGS = (
{_wrap([str(flag) for flag in tables.flags])}
)

# Default_Ignorable_Code_Point (DerivedCoreProperties.txt), inclusive ranges.
DEFAULT_IGNORABLE_RANGES = {_range_tuple(tables.default_ignorable)}
# The unassigned ones outside the Tag block.
UNASSIGNED_DEFAULT_IGNORABLE_RANGES = {_range_tuple(tables.unassigned_ignorable)}
# Variation_Selector (PropList.txt).
VARIATION_SELECTOR_RANGES = {_range_tuple(tables.selectors)}
# Default_Ignorable characters of Script Hangul.
HANGUL_FILLERS = ({fillers})

# RGI_Emoji_Tag_Sequence (emoji-sequences.txt).
RGI_EMOJI_TAG_SEQUENCES = (
{sequences}
)

# Bases of emoji-variation-sequences.txt; each takes both U+FE0E and U+FE0F.
EMOJI_VARIATION_BASES = frozenset((
{_wrap([f"0x{base:X}" for base in tables.emoji_bases])}
))

# StandardizedVariants.txt: base -> selector mask. Bit b (0..13) is U+FE00 + b;
# bits 16..19 are U+180B, U+180C, U+180D and U+180F.
STANDARDIZED_VARIANT_COUNT = {tables.standardized_count}
STANDARDIZED_VARIANTS = {{
{_wrap([f"0x{base:X}:0x{mask:X}" for base, mask in tables.standardized.items()])}
}}

# IVD_Sequences.txt: {tables.ivd_rows} registered sequences, {tables.ivd_pairs} distinct pairs.
# Bases are delta-encoded (IVD_BASE_DELTAS[0] is the first base); bit b of
# IVD_MASKS[i] is selector U+E0100 + b.
IVD_SEQUENCE_COUNT = {tables.ivd_rows}
IVD_PAIR_COUNT = {tables.ivd_pairs}
IVD_BASE_DELTAS = (
{_wrap([str(delta) for delta in ivd_deltas])}
)
IVD_MASKS = (
{_wrap([str(mask) for mask in ivd.values()])}
)
'''


def download(target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    for name, (url, expected) in sorted(SOURCES.items()):
        with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310 - fixed https URLs
            raw = response.read()
        digest = hashlib.sha256(raw).hexdigest()
        if digest != expected:
            raise DataError(f"{url}: SHA-256 {digest} does not match the pinned {expected}")
        (target / name).write_bytes(raw)
        print(f"fetched {name}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--data-dir", type=Path, help="directory holding the pinned data files")
    parser.add_argument("--download", type=Path, metavar="DIR", help="fetch the pinned data files into DIR")
    parser.add_argument("--check", action="store_true", help="exit 1 if the checked-in module is stale; never write")
    parser.add_argument("--output", type=Path, default=OUTPUT, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        if args.download is not None:
            download(args.download)
            if args.data_dir is None:
                args.data_dir = args.download
        if args.data_dir is None:
            parser.error("--data-dir or --download is required")
        generated = render(build_tables(args.data_dir))
    except DataError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    output: Path = args.output
    if args.check:
        try:
            current = output.read_bytes()
        except OSError:
            current = b""
        if current != generated.encode("utf-8"):
            print(f"{output} is stale; rerun without --check", file=sys.stderr)
            return 1
        return 0
    output.write_text(generated, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
