"""Front matter values holding line-break characters round-trip exactly (#374).

Line-break characters (LF, CR, VT, FF, FS, GS, RS, NEL U+0085, LS U+2028, and
PS U+2029) are double-quoted with YAML 1.2 escapes so neither a YAML 1.1
loader nor a line-based front-matter reader sees a value split across lines.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from hypothesis import given, strategies as st

from mcp.extensions.skills._frontmatter import parse_frontmatter

from dead_letter.core import convert
from dead_letter.core.render import RenderedMarkdown, serialize_markdown

# Derived from str.splitlines itself (a superset of YAML 1.1's LF, CR, NEL, LS, PS).
LINE_BREAKS = tuple(
    ch for ch in map(chr, range(0x3000)) if len(f"a{ch}b".splitlines()) == 2
)


def _front_block(document: str) -> str:
    assert document.startswith("---\n")
    block, fence, _body = document.removeprefix("---\n").partition("\n---\n")
    assert fence
    return block + "\n"


def _assert_exact_and_single_line(front_matter: dict) -> str:
    document = serialize_markdown(RenderedMarkdown(front_matter=front_matter, body="Body text."))
    block = _front_block(document)
    assert yaml.safe_load(block) == front_matter
    # The only line breaks in the block are the emitter's own newlines.
    assert block.splitlines() == block.split("\n")[:-1]
    assert document.endswith("\n---\n\nBody text.\n")
    return block


def test_line_break_set_covers_yaml_and_splitlines() -> None:
    assert set(LINE_BREAKS) == set("\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029")


@pytest.mark.parametrize("brk", LINE_BREAKS, ids=[f"U+{ord(ch):04X}" for ch in LINE_BREAKS])
def test_every_front_matter_string_field_round_trips(brk: str) -> None:
    front_matter = {
        "subject": f"Q3 numbers{brk}final draft",
        "from": {"name": f"Ana{brk}Smith", "email": "ana@example.com"},
        "to": [f"Bo{brk}Jones <bo@example.com>", "plain@example.com"],
        "attachments": [f"report{brk}final.pdf", f"{brk}leading.txt", f"trailing{brk}"],
        "headers": {f"X-Key{brk}Name": f"value{brk}", "Subject": f"long {'word ' * 30}{brk}end"},
        "calendar": [f"Sync{brk}(2026-03-06T14:00:00+00:00)"],
    }

    _assert_exact_and_single_line(front_matter)


@pytest.mark.parametrize("brk", ["\x85", "\u2028", "\u2029"])
def test_unicode_line_breaks_are_escaped(brk: str) -> None:
    block = _assert_exact_and_single_line({"subject": f"a{brk}b"})

    assert brk not in block
    assert block == f'subject: "a\\{ {"\x85": "N", "\u2028": "L", "\u2029": "P"}[brk] }b"\n'


def test_values_without_line_breaks_round_trip_with_raw_unicode_and_escaped_tabs() -> None:
    front_matter = {
        "subject": "Re: Caf\u00e9 \u2615 \u6771\u4eac report: 'quoted' #review \U0001F355",
        "from": {"name": "Ana", "email": "ana@example.com"},
        "attachments": ["\u6771\u4eac-2026.pdf", "colon: name.csv"],
        "headers": {"X-Long": "wrap " * 30, "X-Tab": "a\tb"},
    }
    document = serialize_markdown(RenderedMarkdown(front_matter=front_matter, body="Body text."))
    block = _front_block(document)

    assert yaml.safe_load(block) == front_matter
    assert parse_frontmatter(document.encode("utf-8")) == front_matter
    assert "\U0001F355" in block
    assert "\\U0001F355" not in block
    assert 'X-Tab: "a\\tb"\n' in block
    assert block.splitlines() == block.split("\n")[:-1]


def test_serialize_markdown_does_not_call_pyyaml(monkeypatch: pytest.MonkeyPatch) -> None:
    def _unexpected(*args: object, **kwargs: object) -> None:
        raise AssertionError("serialize_markdown must not call PyYAML")

    monkeypatch.setattr(yaml, "dump", _unexpected)
    monkeypatch.setattr(yaml, "safe_dump", _unexpected)
    front_matter = {"subject": "Plain \u00e9 subject", "attachments": ["a.pdf"]}
    document = serialize_markdown(RenderedMarkdown(front_matter=front_matter, body="Body text."))

    assert yaml.safe_load(_front_block(document)) == front_matter
    assert parse_frontmatter(document.encode("utf-8")) == front_matter


_TEXT = st.text(
    alphabet=st.one_of(
        st.sampled_from(LINE_BREAKS + ("\\", '"', "'", ":", "#", "-", " ", "\t", "\ufeff")),
        st.characters(codec="utf-8"),
    ),
    max_size=120,
)


@pytest.mark.parametrize(
    "front_matter",
    [
        {"subject": "Plan---", "headers": {"X": "draft\u00a0"}},
        {"subject": "Plan---"},
        {"subject": "Re", "headers": {"X": "draft\u00a0"}},
        {"subject": "Re", "attachments": ["notes\u3000"]},
    ],
)
def test_trailing_unicode_whitespace_and_dashes_round_trip(front_matter: dict) -> None:
    _assert_exact_and_single_line(front_matter)


@given(
    subject=_TEXT,
    name=_TEXT,
    recipients=st.lists(_TEXT, max_size=4),
    attachments=st.lists(_TEXT, max_size=4),
    headers=st.dictionaries(_TEXT, _TEXT, max_size=4),
)
def test_front_matter_round_trips_any_text(
    subject: str, name: str, recipients: list[str], attachments: list[str], headers: dict[str, str]
) -> None:
    front_matter = {
        "subject": subject,
        "from": {"name": name, "email": "a@example.com"},
        "to": recipients,
        "attachments": attachments,
        "headers": headers,
    }

    _assert_exact_and_single_line(front_matter)


def test_convert_latin1_nel_subject_round_trips(tmp_path: Path) -> None:
    raw = (
        b"From: alice@example.com\r\n"
        b"To: bob@example.com\r\n"
        b"Subject: =?iso-8859-1?Q?Q3_numbers=85final_draft?=\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n"
        b"\r\n"
        b"Body\r\n"
    )
    eml = tmp_path / "message.eml"
    eml.write_bytes(raw)

    result = convert(eml, output=tmp_path / "message.md")

    assert result.success, result.error
    assert result.output is not None
    block = _front_block(result.output.read_text(encoding="utf-8"))
    assert result.subject == "Q3 numbers\x85final draft"
    assert yaml.safe_load(block)["subject"] == result.subject
    assert block.splitlines() == block.split("\n")[:-1]


def test_convert_unicode_line_breaks_in_subject_and_attachment_names_round_trip(tmp_path: Path) -> None:
    raw = (
        b"From: =?utf-8?q?Ana=E2=80=A8Smith?= <ana@example.com>\r\n"
        b"To: =?utf-8?q?Bo=E2=80=A9Jones?= <bo@example.com>\r\n"
        b"Subject: =?utf-8?q?Plan=E2=80=A8B?=\r\n"
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="b"\r\n'
        b"\r\n"
        b"--b\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n"
        b"\r\n"
        b"Body\r\n"
        b"--b\r\n"
        b"Content-Type: application/pdf\r\n"
        b"Content-Disposition: attachment; filename*=utf-8''q3%C2%85final.pdf\r\n"
        b"Content-Transfer-Encoding: base64\r\n"
        b"\r\n"
        b"ZGF0YQ==\r\n"
        b"--b--\r\n"
    )
    eml = tmp_path / "message.eml"
    eml.write_bytes(raw)

    result = convert(eml, output=tmp_path / "message.md")

    assert result.success, result.error
    assert result.output is not None
    block = _front_block(result.output.read_text(encoding="utf-8"))
    loaded = yaml.safe_load(block)
    assert loaded["subject"] == result.subject == "Plan\u2028B"
    # Attachment names are made safe first: a control character such as NEL
    # becomes "_", so a name never carries a line break into the front matter.
    assert loaded["attachments"] == result.attachments == ["q3_final.pdf"]
    assert block.splitlines() == block.split("\n")[:-1]
    assert "\u2028" not in block and "\u2029" not in block and "\x85" not in block
