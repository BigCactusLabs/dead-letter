from __future__ import annotations

import importlib.util
import random
import re
import sys
from pathlib import Path

import pytest

from dead_letter.core.quotes import _ends_with_on_wrote, detect_quote_patterns


def test_detect_quote_patterns_gmail() -> None:
    html = '<div>reply</div><div class="gmail_quote">quoted</div>'

    patterns = detect_quote_patterns(html)

    assert "gmail" in patterns


def test_detect_quote_patterns_outlook() -> None:
    html = '<div id="divRplyFwdMsg">original</div><span id="OLK_SRC_BODY_SECTION">legacy</span>'

    patterns = detect_quote_patterns(html)

    assert "outlook" in patterns


def test_detect_quote_patterns_type_cite_marks_mail_clients() -> None:
    html = '<blockquote type="cite">old</blockquote>'

    patterns = detect_quote_patterns(html)

    assert "thunderbird" in patterns
    assert "apple_mail" in patterns


def test_detect_quote_patterns_yahoo_and_generic_rules() -> None:
    html = '<div class="yahoo_quoted">y</div><blockquote>q</blockquote><p>On Thu someone wrote:</p>'

    patterns = detect_quote_patterns(html)

    assert "yahoo" in patterns
    assert "generic" in patterns


def test_quote_detection_does_not_require_html_to_markdown_visitor(tmp_path: Path, monkeypatch) -> None:
    fake_package = tmp_path / "html_to_markdown"
    fake_package.mkdir()
    (fake_package / "__init__.py").write_text("", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "html_to_markdown", raising=False)

    quotes_path = Path(__file__).parents[2] / "src" / "dead_letter" / "core" / "quotes.py"
    spec = importlib.util.spec_from_file_location("dead_letter_quotes_without_visitor", quotes_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)

    spec.loader.exec_module(module)

    patterns = module.detect_quote_patterns('<div class="gmail_quote">Quoted</div>')

    assert "gmail" in patterns


_REFERENCE_ON_WROTE_RE = re.compile(r"\bon\s+.+\bwrote:\s*$", re.IGNORECASE)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("On Tue, 1 Dec 2026 at 10:00, Alice <alice@example.com> wrote:", True),
        ("On Tue, Dec 1, 2026 Alice wrote:\n", True),
        ("On\nAlice wrote:", True),
        ("on  wrote:", True),
        ("Reply above.\nOn Monday Bob WROTE:  ", True),
        ("On " + "x" * 200_000 + " wrote:", True),
        ("on wrote:", False),
        ("Bon Alice wrote:", False),
        ("On Alice wrote: thanks", False),
        ("On Tuesday\nAlice wrote:", False),
        ("On Tuesday\nwrote:", False),
        ("Alice wrote:", False),
    ],
)
def test_on_wrote_detection_examples(text: str, expected: bool) -> None:
    assert _ends_with_on_wrote(text) is expected
    assert (_REFERENCE_ON_WROTE_RE.search(text) is not None) is expected


def test_on_wrote_detection_matches_reference_pattern_on_generated_corpus() -> None:
    tokens = [
        "on", "On", "ON", "oN", " ", "  ", "\n", "\t", "\r", "\n\n", "wrote:", "WROTE:",
        "Wrote:", "wrote", ":", "x", "_", "1", "é", "bon", "on_", "\u00a0", "\u2028", "\x1c", "*",
    ]
    endings = ["", "wrote:", "wrote: ", "wrote:\n", "Wrote:  \n "]
    rng = random.Random(372)
    for _ in range(20_000):
        text = "".join(rng.choice(tokens) for _ in range(rng.randint(0, 14))) + rng.choice(endings)
        assert _ends_with_on_wrote(text) is (_REFERENCE_ON_WROTE_RE.search(text) is not None), repr(text)


def test_on_wrote_paragraph_marks_generic_quote_pattern() -> None:
    assert "generic" in detect_quote_patterns("<p>On Tue, Dec 1, 2026 Alice &lt;a@example.com&gt; wrote:</p>")
    assert "generic" not in detect_quote_patterns("<p>Alice wrote:</p>")
