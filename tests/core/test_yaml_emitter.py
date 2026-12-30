"""Differential tests for the built-in recursive YAML 1.2 block emitter.

Verifies that emitted front matter round-trips identically under BOTH:
- YAML 1.1 (`yaml.SafeLoader` and `yaml.CSafeLoader`)
- YAML 1.2 Core Schema (`mcp.extensions.skills._frontmatter.parse_frontmatter`)
"""

from __future__ import annotations

import enum
import math
import subprocess
import sys

import pytest
import yaml
from hypothesis import given, settings, strategies as st
from mcp.extensions.skills._frontmatter import parse_frontmatter

from dead_letter.core._yaml import dump_yaml
from dead_letter.core.render import RenderedMarkdown, serialize_markdown
from tests.timing import reference_seconds


def _assert_yaml_11_and_12_equal(front_matter: dict[str, object]) -> str:
    serialized = serialize_markdown(RenderedMarkdown(front_matter=front_matter, body="Body."))
    assert serialized.startswith("---\n")
    block, fence, tail = serialized.removeprefix("---\n").partition("\n---\n")
    assert fence == "\n---\n"
    assert tail == "\nBody.\n"
    yaml_text = block + "\n"

    # Single-line invariant: no raw line-break character inside any emitted line.
    assert yaml_text.splitlines() == yaml_text.split("\n")[:-1]
    # No line inside the front-matter block may be a bare YAML document marker.
    for line in block.split("\n"):
        assert line.strip() not in ("---", "..."), f"bare marker in front matter: {block!r}"

    # Pure-Python PyYAML 1.1
    assert yaml.load(yaml_text, Loader=yaml.SafeLoader) == front_matter
    # LibYAML 1.1 (when compiled)
    if hasattr(yaml, "CSafeLoader"):
        assert yaml.load(yaml_text, Loader=yaml.CSafeLoader) == front_matter
    # YAML 1.2 Core Schema (within MCP's 64 KiB frontmatter parser cap)
    if len(serialized) <= 65_000:
        assert parse_frontmatter(serialized.encode("utf-8")) == front_matter
    return yaml_text


@pytest.mark.parametrize(
    "scalar",
    [
        # Scientific / numeric strings that PyYAML leaves unquoted (yaml/pyyaml#173)
        "1e3",
        "3900e128",
        "1E-5",
        "1.5e+20",
        "1e+0",
        "0",
        "1",
        "-1",
        "+1",
        "00",
        "08",
        "0755",
        "0o755",
        "0O755",
        "0x1a",
        "0X1A",
        "0b101",
        "1_000",
        "1.0",
        ".5",
        "1.",
        "-0.5",
        "+.5",
        "1:23",
        "1:23:45",
        "1:23.4",
        ".inf",
        "-.inf",
        "+.INF",
        ".nan",
        ".NaN",
        ".NAN",
        # YAML 1.1 + 1.2 nulls and booleans
        "",
        "~",
        "null",
        "Null",
        "NULL",
        "true",
        "True",
        "TRUE",
        "false",
        "False",
        "FALSE",
        "yes",
        "Yes",
        "YES",
        "no",
        "No",
        "NO",
        "on",
        "On",
        "ON",
        "off",
        "Off",
        "OFF",
        "y",
        "Y",
        "n",
        "N",
        # Merge / value / tags / anchors / aliases / document markers
        "<<",
        "=",
        "!",
        "&",
        "*",
        "!tag",
        "&anchor",
        "*alias",
        "---",
        "...",
        "---foo",
        "...foo",
        # Timestamps
        "2026-03-05",
        "2026-3-5",
        "2026-03-05T11:35:00+00:00",
        "2026-03-05 11:35:00Z",
        # Syntax indicators and edge whitespace
        " ",
        " leading",
        "trailing ",
        "\u00a0leading",
        "trailing\u00a0",
        "trailing\u3000",
        "-",
        "?",
        ":",
        "- item",
        "? key",
        ": val",
        "-.eml",
        "a:",
        "a: b",
        "a #comment",
        ",a",
        "[a]",
        "{a}",
        "#a",
        "|a",
        ">a",
        "%a",
        "@a",
        "`a",
        "'",
        '"',
        "'quoted'",
        '"quoted"',
        "a\\b",
        # Controls, line breaks, BOM, BMP noncharacters, non-BMP emoji
        "a\tb",
        "a\nb",
        "a\rb",
        "a\x00b",
        "a\x07b",
        "a\x08b",
        "a\x0bb",
        "a\x0cb",
        "a\x1bb",
        "a\x1cb",
        "a\x1db",
        "a\x1eb",
        "a\x7fb",
        "a\x85b",
        "a\u2028b",
        "a\u2029b",
        "a\ufeffb",
        "a\ufffeb",
        "a\uffffb",
        "a\U0001FFFEb",
        "\u0301leading-combining",
        "Lunch \U0001F355",
        "\U00010348-gothic",
    ],
)
def test_ambiguous_and_special_scalars_round_trip_as_keys_and_values(scalar: str) -> None:
    _assert_yaml_11_and_12_equal(
        {
            "value": scalar,
            scalar: "mapped",
            "list": [scalar, {"nested": scalar, scalar: [scalar]}],
        }
    )


def test_typed_scalars_and_nested_containers_preserve_types_and_order() -> None:
    front_matter: dict[str, object] = {
        "source": "takeout.mbox#message-00000001",
        "source_mbox": {
            "archive": "takeout.zip",
            "index": 1,
            "stored_bytes": 4096,
            "container": {
                "format": "zip",
                "member_name": "Takeout/Mail/All mail.mbox",
                "member_bytes": 1048576,
            },
        },
        "empty_str": "",
        "none_val": None,
        "flag_true": True,
        "flag_false": False,
        "zero": 0,
        "negative": -42,
        "float_std": 1.5,
        "float_small_exp": 1e-5,
        "float_large_exp": 1e20,
        "empty_list": [],
        "empty_dict": {},
        "nested_lists": [[1, 2], ["a", []], [{"k": "v"}, {}]],
    }
    yaml_text = _assert_yaml_11_and_12_equal(front_matter)
    assert list(yaml.safe_load(yaml_text).keys()) == list(front_matter.keys())
    # Distinct representations for None vs ""
    assert "empty_str: ''\n" in yaml_text
    assert "none_val: null\n" in yaml_text


def test_special_floats_round_trip_in_yaml_11() -> None:
    text = dump_yaml({"nan": math.nan, "inf": math.inf, "ninf": -math.inf, "neg_zero": -0.0})
    loaded = yaml.safe_load(text)
    assert math.isnan(loaded["nan"])
    assert loaded["inf"] == math.inf
    assert loaded["ninf"] == -math.inf
    assert loaded["neg_zero"] == 0.0
    assert math.copysign(1.0, loaded["neg_zero"]) == -1.0


def test_explicit_keys_past_yaml_simple_key_limit_round_trip() -> None:
    ascii_long = "k" * 1100
    utf8_long = "\u00e9" * 600  # 1200 UTF-8 bytes, < 1024 chars
    emoji_long = "\U0001F355" * 300  # 1200 UTF-8 bytes
    newline_long = ("line\n" * 250) + "end"

    front_matter: dict[str, object] = {
        ascii_long: "scalar",
        utf8_long: ["item1", "1e3"],
        emoji_long: {"inner": "3900e128", "empty": {}},
        newline_long: [],
        "in_list": [
            {ascii_long: "val", "after": 2},
            {utf8_long: [{"deep": "ok"}]},
        ],
    }
    yaml_text = _assert_yaml_11_and_12_equal(front_matter)
    assert "? " in yaml_text


def test_explicit_keys_boundary_at_1000_and_1001_utf8_bytes() -> None:
    # Plain keys at exact 1000 vs 1001 UTF-8 bytes
    plain_1000 = "k" * 1000
    plain_1001 = "k" * 1001
    # Single-quoted key whose formatted form is exactly 1000 vs 1001 bytes (`'a: ...'`)
    quoted_1000 = "a: " + "k" * 995  # formatted: 'a: k...k' -> 2 + 998 = 1000 bytes
    quoted_1001 = "a: " + "k" * 996  # formatted: 1001 bytes
    # Escape-expanded double-quoted key (`"..."` where `\n` expands to 2 bytes)
    escaped_1000 = "\n" * 499  # formatted: 2 + 998 = 1000 bytes
    escaped_1001 = "\n" * 499 + "x"  # formatted: 1001 bytes

    implicit_fm: dict[str, object] = {plain_1000: 1, quoted_1000: 2, escaped_1000: 3}
    implicit_yaml = _assert_yaml_11_and_12_equal(implicit_fm)
    assert "? " not in implicit_yaml

    explicit_fm: dict[str, object] = {plain_1001: 1, quoted_1001: 2, escaped_1001: 3}
    explicit_yaml = _assert_yaml_11_and_12_equal(explicit_fm)
    assert explicit_yaml.count("? ") == 3


def test_non_string_keys_and_scalar_subclasses_round_trip() -> None:
    class Tag(enum.StrEnum):
        KIND = "1e3"

    class Count(enum.IntEnum):
        TWO = 2

    text = dump_yaml(
        {
            None: "none-key",
            True: "true-key",
            False: "false-key",
            7: "int-key",
            1.5: "float-key",
            Tag.KIND: Count.TWO,
        }
    )
    loaded = yaml.safe_load(text)
    assert loaded == {
        None: "none-key",
        True: "true-key",
        False: "false-key",
        7: "int-key",
        1.5: "float-key",
        "1e3": 2,
    }


def test_shared_non_cyclic_containers_emit_without_cycle_false_positive() -> None:
    shared_list = ["a", "1e3"]
    shared_dict = {"x": 1}
    front_matter: dict[str, object] = {
        "first": shared_list,
        "second": shared_list,
        "d1": shared_dict,
        "d2": shared_dict,
    }
    _assert_yaml_11_and_12_equal(front_matter)


def test_lone_surrogates_in_keys_and_values_emit_valid_utf8() -> None:
    front_matter = {
        "source": "bad-\ud800-\udcff.eml",
        "key-\udcfe": ["item-\udc80"],
    }
    serialized = serialize_markdown(RenderedMarkdown(front_matter=front_matter, body="Body."))
    serialized.encode("utf-8")
    block = serialized.removeprefix("---\n").partition("\n---\n")[0] + "\n"
    assert yaml.load(block, Loader=yaml.SafeLoader) == front_matter
    # Strict UTF-8 YAML 1.2 and LibYAML scanners reject lone surrogate code points by spec.
    with pytest.raises(ValueError):
        parse_frontmatter(serialized.encode("utf-8"))
    if hasattr(yaml, "CSafeLoader"):
        with pytest.raises(yaml.YAMLError):
            yaml.load(block, Loader=yaml.CSafeLoader)


def test_subprocess_conversion_works_with_yaml_import_blocked() -> None:
    script = (
        "import sys; sys.modules['yaml'] = None; "
        "from dead_letter import convert_bytes; "
        "raw = b'From: a@example.com\\r\\nTo: b@example.com\\r\\nSubject: 1e3\\r\\n\\r\\nHello\\r\\n'; "
        "out = convert_bytes(raw, source_name='blocked.eml'); "
        "assert out.success and out.markdown is not None; "
        "assert \"subject: '1e3'\\n\" in out.markdown; "
        "assert 'Hello' in out.markdown"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_empty_root_containers_and_scalars() -> None:
    assert dump_yaml({}) == "{}\n"
    assert dump_yaml([]) == "[]\n"
    assert dump_yaml(None) == "null\n"
    assert dump_yaml(True) == "true\n"
    assert dump_yaml("1e3") == "'1e3'\n"


def test_cycles_depth_limit_and_unsupported_types_fail_closed() -> None:
    cyclic_dict: dict[str, object] = {}
    cyclic_dict["self"] = cyclic_dict
    with pytest.raises(ValueError, match="Circular reference"):
        dump_yaml(cyclic_dict)

    cyclic_list: list[object] = []
    cyclic_list.append(cyclic_list)
    with pytest.raises(ValueError, match="Circular reference"):
        dump_yaml({"items": cyclic_list})

    deep: dict[str, object] = {}
    cur = deep
    for _ in range(140):
        nxt: dict[str, object] = {}
        cur["k"] = nxt
        cur = nxt
    with pytest.raises(ValueError, match="maximum nesting depth"):
        dump_yaml(deep)

    for bad in (b"bytes", {1, 2}, object()):
        with pytest.raises(TypeError, match="Unsupported YAML front matter type"):
            dump_yaml({"bad": bad})

    with pytest.raises(TypeError, match="Unsupported YAML front matter type"):
        dump_yaml({("tuple", "key"): "value"})


def test_emitter_scalar_checks_stay_linear_on_pathological_inputs() -> None:
    payloads = [
        "1" * 100_000 + "a",
        "1:23" * 20_000 + "x",
        "2026-01-01" + " " * 50_000 + "x",
        "0" + "_" * 100_000 + "z",
        ('<div class="x">\tline\\path\r\n' * 5_000),
    ]

    def run() -> list[str]:
        return [dump_yaml({"subject": text}) for text in payloads]

    outputs, elapsed = reference_seconds(run)
    assert all(out.endswith("\n") for out in outputs)
    assert elapsed < 0.5


_SAFE_TEXT = st.text(
    alphabet=st.one_of(
        st.sampled_from(
            tuple("0123456789eE+-.:_~#[]{}&*!|>%@`?'\"\\ \t\n\r\x00\x85\u2028\u2029\ufeff\u00a0\U0001F355")
        ),
        st.characters(
            codec="utf-8",
            exclude_categories=("Cs",),
        ),
    ),
    max_size=60,
)
_SCALAR = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-10**12, max_value=10**12),
    st.floats(allow_nan=False, allow_infinity=False, allow_subnormal=False),
    _SAFE_TEXT,
)
_NESTED = st.recursive(
    _SCALAR,
    lambda children: st.one_of(
        st.lists(children, max_size=4),
        st.dictionaries(_SAFE_TEXT, children, max_size=4),
    ),
    max_leaves=20,
)


@settings(max_examples=150)
@given(front_matter=st.dictionaries(_SAFE_TEXT, _NESTED, max_size=5))
def test_hypothesis_nested_front_matter_matches_yaml_11_and_12(
    front_matter: dict[str, object],
) -> None:
    _assert_yaml_11_and_12_equal(front_matter)
