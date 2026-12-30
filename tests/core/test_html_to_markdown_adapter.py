from __future__ import annotations

import random
import re
from dataclasses import replace
from html import escape, unescape
from types import SimpleNamespace

import pytest
from html_to_markdown.options import WarningKind
from markdown_it import MarkdownIt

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


_COMMONMARK = MarkdownIt("commonmark")
# Read every autolink, whatever its scheme, so the check sees what a renderer
# without link validation would make clickable.
_COMMONMARK.validateLink = lambda _url: True


def _live_markup(markdown: str) -> list[tuple[str, str]]:
    """Raw HTML tokens and non-http(s)/mailto autolinks in *markdown*."""
    found = []
    stack = list(_COMMONMARK.parse(markdown))
    while stack:
        token = stack.pop()
        if token.type in {"html_block", "html_inline"}:
            found.append((token.type, token.content))
        if token.type == "link_open" and token.markup == "autolink":
            href = str(token.attrs.get("href", ""))
            if not href.lower().startswith(("http:", "https:", "mailto:")):
                found.append(("autolink", href))
        stack.extend(token.children or [])
    return found


def _code_contents(markdown: str) -> list[str]:
    tokens = _COMMONMARK.parse(markdown)
    contents = [token.content for token in tokens if token.type in {"fence", "code_block"}]
    for token in tokens:
        contents.extend(child.content for child in token.children or [] if child.type == "code_inline")
    return contents


@pytest.mark.parametrize(
    "html",
    [
        "<p>&lt;<span>img src=x onerror=alert(1)&gt;</span></p>",
        "<p>&lt;<span></span>script&gt;alert(1)&lt;/script&gt;</p>",
        "<p>&lt;<!-- c -->img src=x onerror=alert(1)&gt;</p>",
        "<p><span>&lt;</span>script&gt;x</p>",
        "<p>&lt;javascript:alert(1)&gt;</p>",
        "<p>&lt;data:text/html,x&gt;</p>",
    ],
)
def test_adapter_text_less_than_split_from_its_tag_is_escaped(html: str) -> None:
    markdown = convert_html_to_markdown(html)

    assert _live_markup(markdown) == []
    assert markdown.startswith("\\<")


def test_adapter_keeps_safe_email_autolinks_and_inert_less_than() -> None:
    markdown = convert_html_to_markdown(
        "<p>Dave &lt;dave@example.com&gt; wrote 1 &lt; 2 and &lt;&lt;x@example.com&gt;&gt;</p>"
    )

    assert markdown == "Dave <dave@example.com> wrote 1 < 2 and <<x@example.com>>"


def test_adapter_escape_survives_a_backslash_before_the_less_than() -> None:
    markdown = convert_html_to_markdown("<p>a\\&lt;<span>script&gt;x</span></p>")

    assert _live_markup(markdown) == []
    assert _COMMONMARK.render(markdown) == "<p>a\\&lt;script&gt;x</p>\n"


def test_adapter_keeps_a_private_use_character_already_in_the_text() -> None:
    markdown = convert_html_to_markdown("<p>\ue000 &lt;<span>img src=x&gt;</span></p>")

    assert markdown == "\ue000 \\<img src=x>"


def test_adapter_escapes_all_text_markup_when_no_sentinel_is_free(monkeypatch) -> None:
    monkeypatch.setattr(html_to_markdown_adapter, "_LESS_THAN_SENTINEL_RANGES", ((0xE000, 0xE002),))

    markdown = convert_html_to_markdown(
        "<p>\ue000\ue001 &lt;<span>img src=x onerror=alert(1)&gt;</span> &lt;javascript:x&gt;</p>"
    )

    assert _live_markup(markdown) == []
    assert "\ue000\ue001" in markdown


def test_text_preserving_fallback_escapes_text_less_than(monkeypatch) -> None:
    monkeypatch.setattr(html_to_markdown_adapter, "convert", lambda *_args, **_kwargs: {
        "content": "LOSSY", "warnings": [{"kind": "depth_limit_exceeded"}],
    })

    markdown = convert_html_to_markdown(
        '<p>&lt;<span>img src=x onerror=alert(1)&gt;</span> &lt;script&gt;</p><img alt="&lt;svg onload=x&gt;">'
    )

    assert _live_markup(markdown) == []
    assert markdown == "\\<img src=x onerror=alert(1)> \\<script>\n\n\\<svg onload=x>"


@pytest.mark.parametrize("separator", ["\n", "\n  ", "&#13;", "\r", "\r\n", "\u2028", "\x0c", "\n- ", "\n&gt; "])
@pytest.mark.parametrize("fence", ["```", "~~~~", "``<span>`</span>", "<span>```</span>"])
def test_adapter_text_line_break_cannot_open_a_code_fence(separator: str, fence: str) -> None:
    html = (
        f"<p>x{separator}{fence}</p><p>mid</p>"
        "<pre>&lt;img src=x onerror=alert(1)&gt;</pre><p>end</p>"
    )

    markdown = convert_html_to_markdown(html)

    assert _live_markup(markdown) == []
    assert "<img src=x onerror=alert(1)>\n" in _code_contents(markdown)


@pytest.mark.parametrize(
    ("html", "code"),
    [
        ("<pre>```\n1. step\n  - detail\n```</pre>", "```\n1. step\n  - detail\n```\n"),
        ("<pre>````\n  - a\n```\n  - b\n````</pre>", "````\n  - a\n```\n  - b\n````\n"),
        ("<pre>~~~\n  - a\n```\n  - b</pre>", "~~~\n  - a\n```\n  - b\n"),
        ("<pre>**From:** build-bot\nstep 1 ok</pre>", "**From:** build-bot\nstep 1 ok\n"),
        ("<pre>**Sent:** Monday\n``` x\n- 1\n  - 2</pre>", "**Sent:** Monday\n``` x\n- 1\n  - 2\n"),
        ("<ul><li><pre>x\n  - y\n**From:** a\nb</pre></li></ul>", "x\n  - y\n**From:** a\nb\n"),
        ("<blockquote><pre>x\n  - y\n**To:** a\nb</pre></blockquote>", "x\n  - y\n**To:** a\nb\n"),
        ("<ol><li>a<ul><li><pre>```\n  - y</pre></li></ul></li></ol>", "```\n  - y\n"),
        ("<pre>a\u2028```\x0cb</pre>", "a\u2028```\x0cb\n"),
    ],
)
def test_adapter_keeps_code_block_content_verbatim(html: str, code: str) -> None:
    markdown = convert_html_to_markdown(html)

    assert _code_contents(markdown) == [code]


@pytest.mark.parametrize(
    "markdown",
    [
        "```\n1. step\n  - detail\n```",
        "````\n```\n1. step\n  - detail\n```\n````",
        "~~~\n```\n1. step\n  - detail\n~~~",
        "~~~~\n~~~\n1. step\n  - detail\n~~~~",
        "```\n``` not a close\n1. step\n  - detail\n```",
        "> ```\n> 1. step\n>   - detail\n> ```",
        "- ```\n  1. step\n    - detail\n  ```",
        "- ```\n```\n1. step\n  - detail",
    ],
)
def test_list_indentation_leaves_fenced_code_alone(markdown: str) -> None:
    assert html_to_markdown_adapter._normalize_list_indentation(markdown) == markdown


@pytest.mark.parametrize(
    "markdown",
    [
        "```\n**From:** build-bot\nstep 1 ok\n```\n\nMiddle",
        "**From:** A\n```\ncode\n```",
        "**From:** A\n~~~~\n**Sent:** x\ny\n~~~~",
        "````\n```\n**To:** a\nb\n```\n````",
    ],
)
def test_join_wrapped_header_lines_leaves_fenced_code_alone(markdown: str) -> None:
    assert html_to_markdown_adapter._join_wrapped_header_lines(markdown) == markdown


def test_join_wrapped_header_lines_resumes_after_a_fence() -> None:
    markdown = "```\nx\n```\n\n**Sent:** Friday 12:06\nPM  \n**To:** A"

    assert html_to_markdown_adapter._join_wrapped_header_lines(markdown) == (
        "```\nx\n```\n\n**Sent:** Friday 12:06 PM  \n**To:** A"
    )


def test_list_indentation_resumes_after_a_fence() -> None:
    markdown = "````\n```\n````\n\n1. a\n  - b"

    assert html_to_markdown_adapter._normalize_list_indentation(markdown) == (
        "````\n```\n````\n\n1. a\n   - b"
    )


# Code as the reference parser reads it. The commonmark preset stops reading
# below 20 nested blocks; deeply nested bodies need a higher limit.
_DEEP_PARSER = MarkdownIt("commonmark", {"maxNesting": 1000})
_DEEP_PARSER.validateLink = lambda _url: True


def _tokens(markdown: str) -> list:
    tokens = []
    for token in _DEEP_PARSER.parse(markdown):
        tokens.append(token)
        tokens.extend(token.children or [])
    return tokens


def _code(markdown: str) -> list[str]:
    return [token.content for token in _tokens(markdown) if token.type in {"fence", "code_block", "code_inline"}]


@pytest.mark.parametrize("levels", [1, 2, 3, 4])
@pytest.mark.parametrize("tag", ["ul", "ol"])
@pytest.mark.parametrize("quote", [False, True])
def test_adapter_rejoins_header_value_after_a_pre_nested_in_lists(levels: int, tag: str, quote: bool) -> None:
    html = "<pre>code line\n```\n  - y</pre>"
    for level in range(levels):
        html = f"<{tag}><li>item{level}{html}</li><li>next{level}</li></{tag}>"
    if quote:
        html = f"<blockquote>{html}</blockquote>"

    markdown = convert_html_to_markdown(html + "<p><b>From:</b> Alice\nAnderson</p>")

    assert markdown.endswith("\n\n**From:** Alice Anderson")
    assert "code line\n```\n  - y\n" in _code(markdown)


# Text the converter will not render as code is plain text, whatever took it
# out of its code or pre element before conversion.
_PAYLOAD = "<javascript:alert(1)> <https://evil.example/x> <img src=x onerror=alert(1)>"
_FENCE_LOOKING_LINES = "\n".join([
    "```", "~~~", "> ```", "- ~~~", "1. ```", "> - ```", "  ```", "<b>tag</b>", "<https://evil.example/y>", "end",
])
_REAL_PRE = "<pre>&lt;img src=x onerror=alert(2)&gt;</pre>"
_REAL_CODE = "<img src=x onerror=alert(2)>\n"


def _spelled_markup(markdown: str) -> list[tuple[str, str]]:
    """Raw HTML and links; the HTML bodies these tests convert have no link."""
    return [
        (token.type, token.content or str(token.attrs.get("href", "")))
        for token in _tokens(markdown)
        if token.type in {"html_block", "html_inline", "link_open"}
    ]


def _block_code(markdown: str) -> list[str]:
    return [token.content for token in _tokens(markdown) if token.type in {"fence", "code_block"}]


def _rendered(markdown: str) -> str:
    return unescape(re.sub(r"<[^>]*>", "", _DEEP_PARSER.render(markdown)))


@pytest.mark.parametrize("element", ["code", "kbd", "pre"])
@pytest.mark.parametrize("offset", [-2, -1, 0, 1])
def test_adapter_code_text_unwrapped_at_the_depth_limit_is_plain_text(element: str, offset: int) -> None:
    # html and body take two levels: the element sits at the limit plus offset.
    divs = html_to_markdown_adapter._MAX_HTML_ELEMENT_DEPTH - 3 + offset
    html = (
        "<p>top</p>" + "<div>" * divs + f"<{element}>{escape(_PAYLOAD)}</{element}>" + "</div>" * divs + _REAL_PRE
    )

    markdown = convert_html_to_markdown(html)

    assert _spelled_markup(markdown) == []
    if offset < 0:
        assert _code(markdown) == [_PAYLOAD + ("\n" if element == "pre" else ""), _REAL_CODE]
    else:
        assert _code(markdown) == [_REAL_CODE]
        assert _PAYLOAD in _rendered(markdown)


@pytest.mark.parametrize("path", ["sentinel", "escape_misc", "fallback"])
@pytest.mark.parametrize("quotes", [0, 70])
def test_adapter_pre_lines_unwrapped_beyond_the_depth_limit_cannot_open_a_fence(
    monkeypatch, path: str, quotes: int
) -> None:
    if path == "escape_misc":
        monkeypatch.setattr(html_to_markdown_adapter, "_LESS_THAN_SENTINEL_RANGES", ((0xE000, 0xE002),))
    if path == "fallback":
        monkeypatch.setattr(html_to_markdown_adapter, "convert", lambda *_args, **_kwargs: {
            "content": "LOSSY", "warnings": [{"kind": "depth_limit_exceeded"}],
        })
    # Block quotes past the quote limit are unwrapped and add no depth.
    kept_quotes = min(quotes, html_to_markdown_adapter._MAX_BLOCKQUOTE_DEPTH)
    divs = html_to_markdown_adapter._MAX_HTML_ELEMENT_DEPTH - 2 - kept_quotes
    text = "\ue000\ue001 " + _FENCE_LOOKING_LINES
    html = (
        "<blockquote>" * quotes + "<div>" * divs + f"<pre>{escape(text)}</pre>"
        + "</div>" * divs + "</blockquote>" * quotes + _REAL_PRE
    )

    markdown = convert_html_to_markdown(html)

    assert _spelled_markup(markdown) == []
    # Text backticks may still pair into code spans, as in any paragraph.
    assert _block_code(markdown) == ([] if path == "fallback" else [_REAL_CODE])
    # Folding a line break keeps every visible character, markers included.
    visible = "".join(_rendered(markdown).split()).replace("`", "")
    assert "".join(text.split()).replace("`", "") in visible


@pytest.mark.parametrize("element", ["code", "pre"])
def test_adapter_code_inside_block_quotes_beyond_the_quote_limit_stays_code(element: str) -> None:
    depth = html_to_markdown_adapter._MAX_BLOCKQUOTE_DEPTH + 6
    html = "<blockquote>" * depth + f"<{element}>{escape(_PAYLOAD)}</{element}>" + "</blockquote>" * depth

    markdown = convert_html_to_markdown(html)

    assert _spelled_markup(markdown) == []
    assert _code(markdown) == [_PAYLOAD + ("\n" if element == "pre" else "")]


@pytest.mark.parametrize(
    "html",
    [
        "<p>Days:\n1. <span>Monday</span>\n2. <span>Tuesday</span></p>",
        "<p>Q:\n&gt; <span>quoted</span>\n- <b>item</b></p>",
        "<p>a \n\t&gt; - <i>b</i> \n 3) <span>c</span>\n+ </p>",
        "<p>x\n&gt;\n<span>```</span> y \n\n- ~~~ z</p>",
    ],
)
def test_adapter_folded_line_break_keeps_every_visible_character(html: str) -> None:
    # Only the line break, with the spaces and tabs around it, becomes a space.
    spaced = re.sub(r"[ \t]*\n[ \t\n]*", " ", html)

    markdown = convert_html_to_markdown(html)

    assert markdown == convert_html_to_markdown(spaced)
    kinds = {token.type for token in _tokens(markdown)}
    assert not kinds & {"bullet_list_open", "ordered_list_open", "blockquote_open", "fence", "code_block"}


def test_adapter_folds_the_reported_list_and_quote_markers() -> None:
    markdown = convert_html_to_markdown(
        "<p>Days:\n1. <span>Monday</span>\n2. <span>Tuesday</span></p>"
    )

    assert markdown == "Days: 1. Monday 2. Tuesday"


@pytest.mark.parametrize(
    "separator", ["\n\n", "\n \n", " \n\t\n  ", "\n&gt;\n", "\n- \n", "\n1.\n", "\n&gt; - \n", "\n&gt;\n&gt; "]
)
@pytest.mark.parametrize("fence", ["```", "~~~", "<span>```</span>"])
def test_adapter_line_break_runs_cannot_open_a_code_fence(separator: str, fence: str) -> None:
    html = f"<p>x{separator}{fence}</p><p>mid</p>{_REAL_PRE}<p>end</p>"

    markdown = convert_html_to_markdown(html)

    assert _spelled_markup(markdown) == []
    assert _block_code(markdown) == [_REAL_CODE]


def _starts_a_fence_line(text: str) -> bool:
    """Whether a line break in *text* is followed by markers and a fence run."""
    for index, char in enumerate(text):
        if char != "\n":
            continue
        rest = text[index + 1:]
        markers = 0
        while True:
            rest = rest.lstrip(" \t\n")
            marker = re.match(r"[>+*-]|[0-9]{1,9}[.)]", rest)
            if marker is None:
                break
            rest = rest[marker.end():]
            markers += 1
        if rest[:1] in ("`", "~") or (not rest and markers):
            return True
    return False


def test_fold_keeps_every_visible_character_and_leaves_no_fence_line() -> None:
    rng = random.Random(1215)
    alphabet = ["\n", " ", "\t", ">", "-", "+", "*", "1.", "22)", "1234567890.", "```", "~~~", "`", "~", "a", "\\"]
    for size in (1, 2, 3, 5, 8, 13, 30):
        for _ in range(1500):
            text = "".join(rng.choice(alphabet) for _ in range(size))
            folded = html_to_markdown_adapter._fold_block_start_breaks(text)
            assert "".join(folded.split()) == "".join(text.split()), text
            assert not _starts_a_fence_line(folded), (text, folded)


def _fenced_blocks(markdown: str) -> list[str]:
    lines = markdown.split("\n")
    return ["\n".join(lines[slice(*token.map)]) for token in _DEEP_PARSER.parse(markdown) if token.type == "fence"]


@pytest.mark.parametrize("newlines", [1, 2, 3, 4])
@pytest.mark.parametrize(
    "pre",
    [
        "<pre>{}line</pre>",
        "<pre>{}line\n\n</pre>",
        "<pre>{}<b>bold</b>\nline</pre>",
        "<pre><b>{}x</b>\nline</pre>",
        "<pre>{}x&#13;\ny&#13;z</pre>",
        "<blockquote><pre>{}line</pre></blockquote>",
        "<ul><li>item<pre>{}line</pre></li></ul>",
    ],
)
@pytest.mark.parametrize("other", ["a &lt; b", "a &lt;<span>b&gt;</span>", "a\n```", "a&#13;b"])
def test_adapter_pre_lines_do_not_depend_on_changes_to_other_text(newlines: int, pre: str, other: str) -> None:
    body = pre.format("\n" * newlines)

    unchanged = convert_html_to_markdown(f"<p>a b</p>{body}")
    changed = convert_html_to_markdown(f"<p>{other}</p>{body}")

    assert len(_fenced_blocks(unchanged)) == 1
    assert _fenced_blocks(changed) == _fenced_blocks(unchanged)


def test_adapter_flattening_keeps_pre_lines() -> None:
    deep = "<div>" * 600 + "deep" + "</div>" * 600
    for pre in ("<pre>\n\n\nline</pre>", "<pre>&#13;line</pre>", "<pre>&#13;\nline</pre>", "<pre>&#13;&#13;line</pre>"):
        assert _fenced_blocks(convert_html_to_markdown(deep + pre)) == _fenced_blocks(convert_html_to_markdown(pre))


@pytest.mark.parametrize(
    "pre",
    [
        "<pre>&#13;line</pre>",
        "<pre>&#13;\nline</pre>",
        "<pre>&#13;&#10;line</pre>",
        "<pre>\n&#13;line</pre>",
        "<pre>&#13;&#13;line</pre>",
    ],
)
@pytest.mark.parametrize("other", ["a &lt; b", "a &lt;<span>b&gt;</span>", "a\n```"])
def test_adapter_pre_leading_cr_reference_survives_serialization(pre: str, other: str) -> None:
    unchanged = convert_html_to_markdown(f"<p>a b</p>{pre}")
    changed = convert_html_to_markdown(f"<p>{other}</p>{pre}")

    assert len(_fenced_blocks(unchanged)) == 1
    assert _fenced_blocks(changed) == _fenced_blocks(unchanged)


def test_adapter_passes_html_without_changed_text_to_the_converter_as_is(monkeypatch) -> None:
    real_convert = html_to_markdown_adapter.convert
    seen = []

    def recording_convert(html, *, options):
        seen.append(html)
        return real_convert(html, options=options)

    monkeypatch.setattr(html_to_markdown_adapter, "convert", recording_convert)
    html = "<p>a b</p><pre>\n\n\nline</pre><p><code>&lt;b&gt;</code></p>"

    convert_html_to_markdown(html)

    assert seen == [html]


@pytest.mark.parametrize("sep", ["\n", "<br>"])
@pytest.mark.parametrize(
    ("marker", "forbidden_token"),
    [
        ("# heading", "heading_open"),
        ("<span># heading</span>", "heading_open"),
        ("- item", "bullet_list_open"),
        ("1. item", "ordered_list_open"),
        ("&gt; quote", "blockquote_open"),
        ("===", "heading_open"),
        ("---", "heading_open"),
    ],
)
def test_adapter_escapes_line_start_block_markers_after_newline_or_br(sep: str, marker: str, forbidden_token: str) -> None:
    markdown = convert_html_to_markdown(f"<p>Body{sep}{marker}</p>")
    tokens = _COMMONMARK.parse(markdown)

    assert all(token.type != forbidden_token and token.type != "hr" for token in tokens), markdown
    assert _live_markup(markdown) == []
