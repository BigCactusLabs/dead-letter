from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest
from html_to_markdown.options import WarningKind

from dead_letter.core import html_to_markdown_adapter
from dead_letter.core._html_parser import parse_html
from dead_letter.core.html_to_markdown_adapter import convert_html_to_markdown


def test_adapter_converts_html_with_dead_letter_markdown_options() -> None:
    markdown = convert_html_to_markdown("<h1>Subject</h1><pre><code>x = 1</code></pre>")

    assert markdown.startswith("# Subject")
    assert "```" in markdown


def test_adapter_accepts_v3_conversion_result_shape(monkeypatch) -> None:
    monkeypatch.setattr(
        html_to_markdown_adapter,
        "convert",
        lambda *_args, **_kwargs: SimpleNamespace(content="Converted\n"),
    )

    markdown = convert_html_to_markdown("<p>Converted</p>")

    assert markdown == "Converted"


def test_adapter_accepts_early_v3_dict_result_shape(monkeypatch) -> None:
    monkeypatch.setattr(
        html_to_markdown_adapter,
        "convert",
        lambda *_args, **_kwargs: {"content": "Converted\n"},
    )

    markdown = convert_html_to_markdown("<p>Converted</p>")

    assert markdown == "Converted"


def test_adapter_recovers_from_real_converter_depth_warning(monkeypatch) -> None:
    real_convert = html_to_markdown_adapter.convert

    def limited_convert(html, *, options):
        return real_convert(html, options=replace(options, max_depth=8))

    monkeypatch.setattr(html_to_markdown_adapter, "convert", limited_convert)
    warnings = []

    markdown = convert_html_to_markdown(
        "<div>" * 20 + "PAYLOAD" + "</div>" * 20, warnings=warnings
    )

    assert markdown == "PAYLOAD"
    assert [warning["code"] for warning in warnings] == ["html_depth_limit"]


@pytest.mark.parametrize("kind", ["depth_limit_exceeded", WarningKind.depth_limit_exceeded])
def test_adapter_accepts_dict_warning_shape(monkeypatch, kind) -> None:
    monkeypatch.setattr(html_to_markdown_adapter, "convert", lambda *_args, **_kwargs: {
        "content": "LOSSY", "warnings": [{"kind": kind}],
    })
    warnings = []

    markdown = convert_html_to_markdown(
        '<p>A <b>word</b> &amp; text.</p><pre>x\ny</pre><img alt="ALT">',
        warnings=warnings,
    )

    assert markdown == "A word & text.\n\nx\ny\n\nALT"
    assert warnings[0]["code"] == "html_depth_limit"


def test_adapter_keeps_non_skipping_warning_output(monkeypatch) -> None:
    monkeypatch.setattr(html_to_markdown_adapter, "convert", lambda *_args, **_kwargs:
        SimpleNamespace(content="**Converted**", warnings=[SimpleNamespace(kind="encoding_fallback")]))
    warnings = []

    markdown = convert_html_to_markdown("<b>Converted</b>", warnings=warnings)

    assert markdown == "**Converted**"
    assert warnings == []


@pytest.mark.parametrize("tag", ["div", "span", "blockquote"])
def test_adapter_bounds_converter_input_depth(monkeypatch, tag) -> None:
    real_convert = html_to_markdown_adapter.convert
    max_depth = 0

    def checked_convert(html, *, options):
        nonlocal max_depth
        root = parse_html(html).root
        stack = [(root, 1)]
        while stack:
            node, depth = stack.pop()
            if not node.tag.startswith("-"):
                max_depth = max(max_depth, depth)
            if node.mem_id != root.mem_id and node.next is not None:
                stack.append((node.next, depth))
            if node.child is not None:
                stack.append((node.child, depth + 1))
        return real_convert(html, options=options)

    monkeypatch.setattr(html_to_markdown_adapter, "convert", checked_convert)
    warnings = []

    markdown = convert_html_to_markdown(
        f"<{tag}>" * 2000 + "PAYLOAD" + f"</{tag}>" * 2000, warnings=warnings
    )

    assert "PAYLOAD" in markdown
    assert max_depth <= html_to_markdown_adapter._MAX_HTML_ELEMENT_DEPTH
    assert [warning["code"] for warning in warnings] == ["html_depth_flattened"]


def test_adapter_caps_quote_prefixes_before_element_depth_limit() -> None:
    limit = html_to_markdown_adapter._MAX_BLOCKQUOTE_DEPTH
    warnings = []

    markdown = convert_html_to_markdown(
        "<blockquote>" * (limit + 1) + "PAYLOAD" + "</blockquote>" * (limit + 1),
        warnings=warnings,
    )

    assert markdown == "> " * limit + "PAYLOAD"
    assert [warning["code"] for warning in warnings] == ["html_depth_flattened"]


def test_adapter_counts_quote_ancestors_separately_in_sibling_chains() -> None:
    chain = "<blockquote><div>" * 60 + "PAYLOAD" + "</div></blockquote>" * 60
    warnings = []

    markdown = convert_html_to_markdown(chain + chain, warnings=warnings)

    assert markdown.count("PAYLOAD") == 2
    assert max(line.count(">") for line in markdown.splitlines()) == 60
    assert warnings == []


@pytest.mark.parametrize(
    ("html", "text"),
    [
        ("<p>a</p><?pi x?>", "a"),
        ("<div><?php echo 1 ?>t</div>", "t"),
    ],
)
def test_flatten_deep_html_tolerates_tagless_nodes(html: str, text: str) -> None:
    flattened = html_to_markdown_adapter._flatten_deep_html(html)

    assert text in flattened


def test_html_to_markdown_tolerates_tagless_node_when_already_sanitized() -> None:
    from dead_letter.core.html import html_to_markdown

    result = html_to_markdown("<p>a</p><?pi x?>", already_sanitized=True)

    assert "a" in result.markdown


def test_text_preserving_fallback_returns_empty_without_root(monkeypatch) -> None:
    monkeypatch.setattr(
        html_to_markdown_adapter,
        "parse_html",
        lambda _html: SimpleNamespace(body=None, root=None),
    )

    assert html_to_markdown_adapter._text_preserving_fallback("ignored") == ""


def test_flatten_deep_html_returns_original_without_serialization(monkeypatch) -> None:
    tree = parse_html("<p>Original</p>")
    monkeypatch.setattr(html_to_markdown_adapter, "_MAX_HTML_ELEMENT_DEPTH", 1)
    monkeypatch.setattr(
        html_to_markdown_adapter,
        "_unwrap_preserving_boundaries",
        lambda *_args, **_kwargs: None,
    )

    parsed_tree = SimpleNamespace(root=tree.root, html=None)
    html = "<p>Original</p>"

    flattened = html_to_markdown_adapter._flatten_deep_html_tree(parsed_tree, html)

    assert flattened == html


OUTLOOK_2003_REPLY = (
    "<p>Hi. I am fine.</p>"
    "<div><hr>"
    "<p><b>From:</b> Alexander L [mailto:abc@example.com] <br>\n"
    "<b>Sent:</b> Friday, June 27, 2014 12:06\nPM<br>\n"
    "<b>To:</b> Alexander<br>\n"
    "<b>Subject:</b> Test message</p></div>"
    "<p>Hello! How are you?</p>"
)


def test_adapter_rejoins_header_value_wrapped_in_html_source() -> None:
    markdown = convert_html_to_markdown(OUTLOOK_2003_REPLY)

    assert "**Sent:** Friday, June 27, 2014 12:06 PM  \n**To:** Alexander" in markdown
    assert "\n\nHello! How are you?" in markdown


@pytest.mark.parametrize(
    "markdown",
    [
        "**From:** A  \n**Sent:** Monday  \n**Subject:** Hi\n\nBody line\nsecond line",
        "**Note:** first\nsecond",
        "Plain paragraph\nwrapped line\n**From:** A",
        "**Subject:** Hi\\\nBody after a backslash break",
    ],
)
def test_join_wrapped_header_lines_leaves_other_text_alone(markdown: str) -> None:
    assert html_to_markdown_adapter._join_wrapped_header_lines(markdown) == markdown


def test_join_wrapped_header_lines_handles_several_continuations() -> None:
    markdown = "**To:** a@example.com;\nb@example.com;\nc@example.com  \n**Subject:** Hi"

    assert html_to_markdown_adapter._join_wrapped_header_lines(markdown) == (
        "**To:** a@example.com; b@example.com; c@example.com  \n**Subject:** Hi"
    )
