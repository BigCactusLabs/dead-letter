from __future__ import annotations

import pytest

from dead_letter.core.html import html_to_markdown


def test_html_to_markdown_sanitizes_and_converts() -> None:
    html = '<div><script>alert(1)</script><p>Hello <strong>World</strong></p></div>'

    result = html_to_markdown(html)

    assert "script" not in result.markdown.lower()
    assert "Hello" in result.markdown
    assert "World" in result.markdown


def test_html_to_markdown_collects_quote_patterns() -> None:
    html = '<div class="gmail_quote">Quoted</div>'

    result = html_to_markdown(html)

    assert "gmail" in result.quote_patterns


def test_html_to_markdown_optionally_keeps_raw_html() -> None:
    html = '<p>Body</p>'

    result = html_to_markdown(html, include_raw_html=True)

    assert result.raw_html is not None
    assert "<p>Body</p>" in result.raw_html


@pytest.mark.parametrize("detect_quotes", [True, False])
def test_html_to_markdown_escapes_text_less_than_across_nodes(detect_quotes: bool) -> None:
    html = (
        "<p>&lt;<span>img src=x onerror=alert(1)&gt;</span></p>"
        "<pre>&lt;<b>b</b>&gt;</pre><p><code>&lt;i&gt;</code></p>"
    )

    result = html_to_markdown(html, detect_quotes=detect_quotes)

    assert result.markdown == "\\<img src=x onerror=alert(1)>\n\n```\n<b>\n```\n\n`<i>`"
