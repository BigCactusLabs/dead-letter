"""Reply and forward detection keeps authored text (#373)."""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from dead_letter.core import ConvertOptions, convert
from dead_letter.core.types import ThreadMode

MODES = [ThreadMode.LATEST, ThreadMode.STRUCTURED]


def _markdown(tmp_path: Path, body: str, subtype: str = "plain", **options: object) -> str:
    directory = tmp_path / f"run{len(list(tmp_path.iterdir()))}"
    directory.mkdir()
    source, output = directory / "m.eml", directory / "m.md"
    source.write_text(
        "From: a@example.test\nSubject: s\nMIME-Version: 1.0\n"
        f"Content-Type: text/{subtype}; charset=utf-8\n"
        "Content-Transfer-Encoding: 8bit\n\n" + body + "\n",
        encoding="utf-8",
    )
    result = convert(source, output=output, options=ConvertOptions(**options))
    assert result.success, result.error
    return output.read_text(encoding="utf-8").split("---\n", 2)[2].strip()


# strip_disclaimers ----------------------------------------------------------

def test_sentence_starting_with_disclaimer_is_kept(tmp_path: Path) -> None:
    body = (
        "Hi team,\n\nDisclaimers in section 4 of the contract still need legal review.\n\n"
        "The rest of the contract is fine; please sign by Friday."
    )

    assert _markdown(tmp_path, body, strip_disclaimers=True) == body
    assert _markdown(tmp_path, "Hi.\n\nConfidentiality notices go out Monday.", strip_disclaimers=True) == (
        "Hi.\n\nConfidentiality notices go out Monday."
    )


@pytest.mark.parametrize(
    "block",
    [
        "Disclaimer: This message is confidential.",
        "DISCLAIMER\nThis message is confidential.",
        "Confidentiality Notice : This message is confidential.",
        "Disclaimer",
    ],
    ids=["colon", "own_line", "spaced_colon", "last_line"],
)
def test_disclaimer_block_is_still_removed(tmp_path: Path, block: str) -> None:
    body = f"Please sign by Friday.\n\n{block}"

    assert _markdown(tmp_path, body, strip_disclaimers=True) == "Please sign by Friday."
    assert block.split("\n")[-1] in _markdown(tmp_path, body)


def test_disclaimer_pattern_is_linear_in_killable_process() -> None:
    script = textwrap.dedent("""\
        import time

        from dead_letter.core.zone_cleanup import _DISCLAIMER_RE

        for name, text in {
            'long_line': '\\nDisclaimer' + ' ' * 100_000 + 'x',
            'short_lines': '\\nDisclaimer  x' * 10_000,
        }.items():
            started = time.perf_counter()
            assert _DISCLAIMER_RE.sub('', text) == text
            elapsed = time.perf_counter() - started
            assert elapsed < 2, (name, elapsed)
        print('disclaimer bounded')
    """)
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "disclaimer bounded" in result.stdout


# Structured attribution parsing ---------------------------------------------

_LINKED = '<a href="mailto:ivan@example.test">ivan@example.test</a>'


def _gmail_reply(address: str) -> str:
    return (
        '<div dir="ltr">Sounds good.</div><div class="gmail_quote">'
        '<div dir="ltr" class="gmail_attr">On Mon, Mar 4, 2024 at 9:00 AM Ivan &lt;'
        + address + '&gt; wrote:<br></div>'
        '<blockquote class="gmail_quote"><p>Earlier question?</p></blockquote></div>'
    )


@pytest.mark.parametrize("strip_quoted_headers", [False, True])
def test_gmail_linked_address_attribution_is_parsed(tmp_path: Path, strip_quoted_headers: bool) -> None:
    expected = (
        "Sounds good.\n\n## From Ivan <ivan@example.test> (Mon, Mar 4, 2024 at 9:00 AM)\n\n"
        "Earlier question?"
    )
    options = {"thread_mode": ThreadMode.STRUCTURED, "strip_quoted_headers": strip_quoted_headers}

    assert _markdown(tmp_path, _gmail_reply(_LINKED), "html", **options) == expected
    assert _markdown(tmp_path, _gmail_reply("ivan@example.test"), "html", **options) == expected


@pytest.mark.parametrize(
    ("line", "sender"),
    [
        ("On Mon, Mar 4, 2024 at 9:00 AM Ivan <<ivan@example.test>> wrote:", "Ivan <ivan@example.test>"),
        ("On Mon, Mar 4, 2024 at 9:00 AM Ivan\n<<ivan@example.test>> wrote:", "Ivan <ivan@example.test>"),
        ("Am Mo., 4. März 2024 um 09:00 Uhr schrieb Ivan <<ivan@example.test>>:", "Ivan <ivan@example.test>"),
        ("Le lun. 4 mars 2024 à 09:00, Ivan <<ivan@example.test>> a écrit :", "Ivan <ivan@example.test>"),
        ("El lun, 4 mar 2024 a las 9:00, Ivan <<ivan@example.test>> escribió:", "Ivan <ivan@example.test>"),
    ],
    ids=["gmail", "gmail_wrapped", "german", "french", "spanish"],
)
def test_linked_address_sender_loses_doubled_brackets(line: str, sender: str) -> None:
    from dead_letter.core.attribution import parse_attribution_line

    match = parse_attribution_line(f"{line}\n> Earlier.\n")

    assert match is not None
    assert match.metadata.from_ == sender
    assert match.matched_text == f"{line}\n"


def test_structured_reply_keeps_quoted_paragraph_breaks(tmp_path: Path) -> None:
    body = (
        "Sounds good.\n\nOn Mon, Mar 4, 2024 at 9:00 AM Ivan <ivan@example.test> wrote:\n"
        "> First paragraph.\n>\n> Second paragraph.\n> > \n> > Nested."
    )

    assert _markdown(tmp_path, body, thread_mode=ThreadMode.STRUCTURED) == (
        "Sounds good.\n\n## From Ivan <ivan@example.test> (Mon, Mar 4, 2024 at 9:00 AM)\n\n"
        "First paragraph.\n\nSecond paragraph.\n\nNested."
    )


def test_attribution_patterns_are_linear_in_killable_process() -> None:
    script = textwrap.dedent("""\
        import time

        from dead_letter.core.attribution import _strip_leading_quote_markers, parse_attribution_line

        for name, text in {
            'gmail_brackets': 'On Mon, Mar 4, 2024 at 9:00 AM ' + '<<a' * 30_000 + ' wrote:',
            'gmail_closers': 'On Mon, Mar 4, 2024 at 9:00 AM <' + 'a>>' * 30_000 + ' wrote:',
            'gmail_short_lines': 'On Mon, Mar 4, 2024 <<a>>\\n' * 10_000,
        }.items():
            if name == 'gmail_short_lines':
                assert text.count('\\n') == 10_000
            started = time.perf_counter()
            assert parse_attribution_line(text) is None
            elapsed = time.perf_counter() - started
            assert elapsed < 2, (name, elapsed)
        for name, text in {
            'quote_long_line': '> ' * 50_000 + 'x',
            'quote_short_lines': '>\\n> \\n> > x\\n' * 10_000,
        }.items():
            if name == 'quote_short_lines':
                assert text.count('\\n') == 30_000
            started = time.perf_counter()
            _strip_leading_quote_markers(text)
            elapsed = time.perf_counter() - started
            assert elapsed < 2, (name, elapsed)
        print('attribution bounded')
    """)
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "attribution bounded" in result.stdout



@pytest.mark.parametrize("space", ["\u00a0", "\u3000", "\u2002", "\t"])
def test_nested_quote_markers_accept_horizontal_space(tmp_path: Path, space: str) -> None:
    body = f"New.\nOn March 4, Ivan wrote:\n> First\n>\n>{space}> Older."
    assert _markdown(tmp_path, body, thread_mode="structured").endswith("First\n\nOlder.")
