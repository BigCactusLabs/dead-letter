"""The opt-in Lexbor serializer writes no raw HTML, and the dialect the pipeline reads.

Gates for the prototype behind ``convert_html_to_markdown(..., backend="lexbor")``:

1. adversarial and random HTML, read by a CommonMark and a GFM parser with raw
   HTML enabled, which must find no markup that the document does not have;
2. the ``email_bench`` corpora, scored by their own scorer, against the default backend;
3. the replies and forwards in nine languages;
4. time, against the default backend.
"""

from __future__ import annotations

import functools
import importlib.util
import itertools
import json
import random
import re
import sys
import time
from collections import Counter
from email import message_from_bytes, policy
from html import escape
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st
from markdown_it import MarkdownIt

from dead_letter.core import _lexbor_markdown, html as html_stage
from dead_letter.core._html_parser import parse_html
from dead_letter.core.code_fences import _CodeFenceTracker
from dead_letter.core.html_to_markdown_adapter import convert_html_to_markdown
from dead_letter.core.render import _SAFE_AUTOLINK_RE
from dead_letter.core.sanitize import _ALLOWED_TAGS, sanitize_html
from tests.core import test_multilingual_replies as replies, test_text_never_image as never
from tests.timing import reference_seconds

REPO = Path(__file__).resolve().parents[2]
with patch.object(sys, "path", [str(REPO), *sys.path]):
    from benchmarks.email_bench import external, runner

EVIL = "<img src=x onerror=alert(1)>"
EVIL_TEXT = escape(EVIL)


def _parsers() -> list[MarkdownIt]:
    # Raw HTML on, no nesting limit that would hide what is deeper, and every
    # destination accepted, so that the checks below see all a reader could.
    options = {"html": True, "maxNesting": 10_000, "linkify": False}
    parsers = [MarkdownIt("commonmark", options), MarkdownIt("gfm-like", options)]
    for parser in parsers:
        parser.validateLink = lambda _url: True  # type: ignore[method-assign]
        # As written: the normalization of markdown-it-py loses a ":" at the end.
        parser.normalizeLink = lambda url: url  # type: ignore[method-assign]
    return parsers


COMMONMARK, GFM = PARSERS = _parsers()


def lexbor(html: str, **options: object) -> str:
    return convert_html_to_markdown(html, backend="lexbor", **options)  # type: ignore[arg-type]


def _tokens(parser: MarkdownIt, markdown: str) -> list:
    """All tokens, those inside the alt text of images left out."""
    tokens = []
    for token in parser.parse(markdown):
        tokens.append(token)
        tokens += token.children or []
    return tokens


def _types(markdown: str) -> set[str]:
    return {token.type for parser in PARSERS for token in _tokens(parser, markdown)}


def _code(markdown: str) -> list[str]:
    return [token.content for token in _tokens(COMMONMARK, markdown) if token.type in ("fence", "code_block", "code_inline")]


def _visible(parser: MarkdownIt, markdown: str) -> str:
    """What a reader shows, without white space, and with the alt text of images."""
    parts: list[str] = []

    def add(tokens: list) -> None:
        for token in tokens:
            if token.type in ("text", "code_inline", "fence", "code_block", "html_block", "html_inline"):
                parts.append(token.content)
            elif token.children:
                add(token.children)

    add(parser.parse(markdown))
    return "".join("".join(parts).split())


def assert_no_raw_html(markdown: str) -> None:
    for parser in PARSERS:
        raw = [token.content for token in _tokens(parser, markdown) if token.type in ("html_block", "html_inline")]
        assert raw == [], markdown


# What a Markdown block may come from.
_BLOCK_SOURCES = {
    "heading_open": "h1,h2,h3,h4,h5,h6", "blockquote_open": "blockquote", "hr": "hr", "bullet_list_open": "ul,ol,li",
    "ordered_list_open": "ol", "fence": "pre", "table_open": "table", "code_inline": "code", "strong_open": "b,strong",
    "em_open": "i,em,b,strong",
}


def _url(value: str | None) -> str:
    """A destination as a browser reads it, with its percent-encoding undone."""
    return unquote(re.sub(r"[\t\r\n]", "", value or "").strip("".join(map(chr, range(0x21)))))


def assert_only_markup_of(html: str, markdown: str) -> None:
    """Everything that is markup for a reader comes from an element of *html*."""
    assert_no_raw_html(markdown)
    tree = parse_html(html)
    images = Counter(_url(node.attributes.get("src")) for node in tree.css("img"))
    links = {_url(node.attributes.get("href")) for node in tree.css("a")}
    text = tree.root.text(deep=True) if tree.root is not None else ""
    text += "".join(node.attributes.get("alt") or "" for node in tree.css("img"))
    for parser in PARSERS:
        tokens = _tokens(parser, markdown)
        shown = Counter(unquote(str(token.attrs["src"])) for token in tokens if token.type == "image")
        assert shown <= images, (html, markdown)
        for token in tokens:
            if token.type != "link_open":
                continue
            href = str(token.attrs["href"])
            if token.markup == "autolink" and href.startswith("mailto:") and f"<{href[7:]}>" in text:
                # An address the sender wrote in angle brackets, as with the default backend.
                assert _SAFE_AUTOLINK_RE.fullmatch(f"<{href[7:]}>"), (html, markdown)
                continue
            assert unquote(href) in links, (html, markdown)
        for token in tokens:
            if token.type == "em_open" and token.markup == "_":
                # Left alone in a bare URL, which has to stay usable as it is.
                assert re.search(r"(?i)://|www\.", text), (html, markdown)
                continue
            assert token.type not in ("code_block", "s_open"), (html, markdown)
            if token.type in _BLOCK_SOURCES:
                assert tree.css_first(_BLOCK_SOURCES[token.type]) is not None, (token.type, html, markdown)


# --- The gate itself ----------------------------------------------------------


def test_the_serializer_is_used_only_when_asked_for(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("the prototype is not the default")

    html = "<p>a~b</p><table><tr><td>k</td><td>long value</td></tr></table>"
    default = convert_html_to_markdown(html)
    monkeypatch.setattr(_lexbor_markdown, "serialize_html_to_markdown", refuse)

    assert convert_html_to_markdown(html) == convert_html_to_markdown(html, backend="html_to_markdown") == default
    assert html_stage.html_to_markdown(html).markdown == default
    with pytest.raises(AssertionError, match="not the default"):
        lexbor(html)


@pytest.mark.parametrize("backend", ["typo", "Lexbor", "html-to-markdown", "", None])
def test_an_unknown_backend_is_refused(backend: object) -> None:
    with pytest.raises(ValueError, match=re.escape(f"Unsupported HTML-to-Markdown backend: {backend!r}")):
        convert_html_to_markdown("<p>a</p>", backend=backend)  # type: ignore[arg-type]


def test_a_document_that_was_parsed_already_is_not_parsed_again(monkeypatch: pytest.MonkeyPatch) -> None:
    html = "<h1>A</h1><p>b <b>c</b></p>"
    tree = parse_html(html)
    monkeypatch.setattr(_lexbor_markdown, "parse_html", lambda _html: pytest.fail("parsed again"))

    assert lexbor(html, parsed_tree=tree) == "# A\n\nb **c**"


# --- Gate 1: no raw HTML, no markup out of text -------------------------------

ADVISORY_VECTORS = {
    # GHSA-2m7w-vjxh-3jpw: a bare CR ends the line, the quote and the fence.
    "cr_in_quoted_pre": f"<blockquote><pre>a&#13;{EVIL_TEXT}</pre></blockquote>",
    "crlf_in_quoted_pre": f"<blockquote><pre>a&#13;&#10;{EVIL_TEXT}</pre></blockquote>",
    "cr_in_list_pre": f"<ul><li><pre>a&#13;&#13;{EVIL_TEXT}</pre></li></ul>",
    "cr_in_quoted_code": f"<blockquote><p><code>a&#13;{EVIL_TEXT}</code></p></blockquote>",
    # A block between inline delimiters fuses its fence with the text behind it.
    "pre_in_bold": f"<b><pre>a</pre></b>b<pre>{EVIL_TEXT}</pre>",
    "pre_in_link": f'<a href="https://a.example"><pre>a</pre></a>b<pre>{EVIL_TEXT}</pre>',
    "pre_in_span": f"<span><pre>a</pre></span>b<pre>{EVIL_TEXT}</pre>",
    "pre_in_sup": f"<sup><pre>a</pre></sup>b<pre>{EVIL_TEXT}</pre>",
    "table_in_em": f"<em><table>y</table></em><code>{EVIL_TEXT}</code>",
    "data_table_in_em": f"<em><table><tr><td>y</td><td>z</td></tr></table></em><code>{EVIL_TEXT}</code>",
    # An image written as raw HTML starts an HTML block.
    "image_before_code": f'<img src="/a"><br><code>{EVIL_TEXT}</code>',
    # Code without text leaves backticks that pair with later ones.
    "empty_code": f"<code>\n</code>x<code>``{EVIL_TEXT}</code>",
    "empty_code_crlf": f"<code>&#13;&#10;</code>x<code>``{EVIL_TEXT}</code>",
}


@pytest.mark.parametrize("name", sorted(ADVISORY_VECTORS))
def test_justhtml_advisory_vectors_stay_code(name: str) -> None:
    html = ADVISORY_VECTORS[name]
    for source in (html, sanitize_html(html)):
        markdown = lexbor(source)

        assert_only_markup_of(source, markdown)
        assert EVIL in "\n".join(_code(markdown)), markdown


def test_a_code_block_keeps_its_prefix_on_every_line() -> None:
    html = f"<blockquote><ul><li><pre>a&#13;b&#13;&#10;&#13;{EVIL_TEXT}</pre></li></ul></blockquote>"

    assert lexbor(html) == f"> - ```\n>   a\n>   b\n>\n>   {EVIL}\n>   ```"


# The parts of a line that would start a block, cut in two by elements.
SPLIT_MARKERS = [
    ("#", " x"), ("##", " x"), ("&gt;", " q"), ("&gt;", "q"), ("3", ". item"), ("1", ". item"), ("12345", "6789) item"),
    ("-", " item"), ("+", " item"), ("*", " item"), ("-", "--"), ("---", ""), ("* *", " *"), ("__", "_"), ("_ _", " _"),
    ("``", "`"), ("```", ""), ("```", "sh"), ("~~", "~"), ("~~~", " sh"), ("| a |", " b |"), ("=", "=="), ("-", ""),
    ("#", ""), ("2.", ""), ("&lt;", "img src=x onerror=alert(1)&gt;"), ("&lt;", "!-- "), ("&lt;", "/b&gt;"), ("&lt;", "?x"),
    ("&lt;", "https://evil.example&gt;"), ("&lt;java", "script:alert(1)&gt;"), ("[a]", ": https://evil.example"),
    ("[a", "]: https://evil.example 'x'"), ("!", "[a](https://evil.example)"), ("![a]", "(https://evil.example)"),
    ("[a]", "(https://evil.example)"), ("&amp;", "lt;img src=x&amp;gt;"), ("\\", "[a](https://evil.example)"),
    ("\\", "&lt;img src=x&gt;"), ("!\\", "[a](https://evil.example)"),
]
SPLITS = ["<span>{}</span><span>{}</span>", "{}<b></b>{}", "{}<!-- c -->{}", "<sup>{}</sup>{}", "{}{}", "<b>{}</b>{}"]


@pytest.mark.parametrize("split", SPLITS)
@pytest.mark.parametrize("marker", SPLIT_MARKERS, ids=lambda marker: "".join(marker))
def test_text_is_no_markup_wherever_elements_cut_it(marker: tuple[str, str], split: str) -> None:
    text = split.format(*marker)
    blocks = [
        f"<p>{text}</p>", f"<p>a | b<br>{text}<br>c</p>", f"<p>a\n{text}</p>", f"<div>a</div>{text}", f"<li>{text}</li>",
        f"<blockquote>a<br>{text}</blockquote>", f"<h2>{text}</h2>", f"<ul><li>a<ul><li>{text}</li></ul></li></ul>",
        f"<table><tr><td>{text}</td><td>b</td></tr></table>", f"<table><tr><td>a</td></tr><tr><td>{text}</td></tr></table>",
        f'<a href="/u">{text}</a>', f"<ol><li>a</li><li>{text}</li></ol>",
    ]
    for block in blocks:
        for html in (block, sanitize_html(block)):
            markdown = lexbor(html)

            assert_only_markup_of(html, markdown)
            expected = "".join((parse_html(html).body.text(deep=True) or "").split())  # type: ignore[union-attr]
            assert _visible(GFM, markdown).replace("*", "") == expected.replace("*", ""), (html, markdown)


def test_line_starts_are_escaped_after_the_pieces_are_joined() -> None:
    cases = {
        "<span>#</span><span> heading</span>": "\\# heading",
        "<span>1</span><span>. item</span>": "1\\. item",
        "<span>3</span><span>) item</span>": "3\\) item",
        "<span>&gt;</span><span> quote</span>": "\\> quote",
        "<span>-</span><span> item</span>": "\\- item",
        "<span>---</span>": "\\---",
        "<span>| a | b |</span>": "\\| a | b |",
        "<span>```</span>": "\\`\\`\\`",
        "a<br>===": "a  \n\\===",
        # Not a marker: nothing to escape.
        "#tag -5 3.5 1.item": "#tag -5 3.5 1.item",
    }
    assert {html: lexbor(f"<p>{html}</p>") for html in cases} == cases


_BLOCK_FRAMES = [
    "<p>{}</p>", "<h1>{}</h1>", "<table><tr><td>{}</td><td>z</td></tr></table>", "<ul><li>{}</li></ul>", "<p>a<br>{}<br>b</p>",
]


@pytest.mark.parametrize("frame", _BLOCK_FRAMES)
@pytest.mark.parametrize("inline", [
    "___<code>a</code>___", '___<a href="/u">x</a>___', '___<img src="/i" alt="x">___', "___<b>a</b>___", "<b>___</b>a<b>___</b>",
])
def test_a_rule_that_touches_markup_is_no_emphasis(inline: str, frame: str) -> None:
    html = frame.format(inline)
    markdown = lexbor(html)

    assert_only_markup_of(html, markdown)
    assert "\\_\\_\\_" in markdown
    # The elements of the document are still there, and nothing else is.
    assert _types(markdown) == _types(lexbor(html.replace("___", "x")))
    assert _visible(GFM, markdown).count("___") == 2


def test_rules_between_all_kinds_of_pieces_are_no_emphasis() -> None:
    parts = [
        "___", "____", "a", " ", "<br>", "<b>___</b>", "<i>___</i>", "<b>a ___</b>", "<code>c</code>", '<a href="/u">___</a>',
        '<a href="/u">x</a>', '<img src="/i" alt="___">',
    ]
    for chosen in itertools.product(parts, repeat=4):
        html = f"<p>{''.join(chosen)}</p>"
        markdown = lexbor(html)
        for token in _tokens(COMMONMARK, markdown):
            assert token.type not in ("em_open", "strong_open") or token.markup[0] == "*", (html, markdown)


def test_a_rule_that_stands_alone_keeps_its_spelling() -> None:
    cases = {
        "a ___ b": "a ___ b", "___ a ___": "___ a ___", "___ <b>a</b> ___": "___ **a** ___", "<b>a ___ b</b>": "**a ___ b**",
        "<b>a</b><br>___ b": "**a**  \n___ b",
    }
    assert {html: lexbor(f"<p>{html}</p>") for html in cases} == cases


@pytest.mark.parametrize("value", [
    f'"{EVIL}', f"`{EVIL}`", "](https://evil.example)", "![x](https://evil.example)", '" onerror="x', "\\", "\\\\", "]", "[",
    "a\n\n# b", "a\r\rb", "```", "&lt;img src=x&gt;", "&quot; x", "[a]: https://evil.example", "|", "\\|", "<a@b.example>",
    ") ![x](https://evil.example", "https://evil.example/`", "www.evil.example/(", "<!--", "!", "\u2028# x",
])
def test_attribute_values_stay_in_their_attribute(value: str) -> None:
    quoted = escape(value)
    for html in (
        f'<p>!<a href="/u" title="{quoted}">x</a>!</p><pre>{EVIL_TEXT}</pre>',
        f'<p><a href="/u" title="{quoted}"></a><code>{EVIL_TEXT}</code></p>',
        f'<p><img src="/u" alt="{quoted}" title="{quoted}"><code>{EVIL_TEXT}</code></p>',
        f'<p><img alt="{quoted}"><code>{EVIL_TEXT}</code></p>',
        f'<p><a href="/u"><img src="/i" alt="{quoted}" title="{quoted}"></a></p>',
        f'<table><tr><td><a href="/u" title="{quoted}">{quoted}</a></td><td><img src="/i" alt="{quoted}" title="{quoted}"></td></tr></table>',
        f'<p><a href="https://a.example/{quoted}">x</a><code>{EVIL_TEXT}</code></p>',
        f'<p><img src="https://a.example/{quoted}" alt="x"><code>{EVIL_TEXT}</code></p>',
        f'<h2><a href="/u" title="{quoted}">x</a></h2>',
    ):
        markdown = lexbor(html)

        assert_only_markup_of(html, markdown)
        for parser in PARSERS:
            tokens = _tokens(parser, markdown)
            count = len(re.findall(r"<a ", html)), len(re.findall(r"<img src", html))
            # Alt text without an image is text, and may hold an address.
            assert (sum(t.type == "link_open" and t.markup != "autolink" for t in tokens), sum(t.type == "image" for t in tokens)) == count, markdown


@pytest.mark.parametrize("url", [
    "javascript:alert(1)", "JaVaScRiPt:alert(1)", " javascript:alert(1)", "java\tscript:alert(1)", "java\nscript:alert(1)",
    "\x01javascript:alert(1)", "vbscript:x", "data:text/html,<script>alert(1)</script>", "data:image/png;base64,AAAA",
    "file:///etc/passwd", "ftp://a.example", "x:y", ":x", "",
])
def test_a_destination_with_another_scheme_is_dropped(url: str) -> None:
    markdown = lexbor(f'<p><a href="{escape(url)}">label</a> <img src="{escape(url)}" alt="alt"></p>')

    assert markdown == "label alt"


@pytest.mark.parametrize("url", ["javascript&#58;alert(1)", "javascript&colon;alert(1)", "javascript&#x3a;alert(1)"])
def test_a_reference_in_a_destination_is_not_decoded_into_a_scheme(url: str) -> None:
    for parser in PARSERS:
        tokens = _tokens(parser, lexbor(f'<a href="{escape(url)}">x</a>'))
        hrefs = [str(token.attrs["href"]) for token in tokens if token.type == "link_open"]
        assert [unquote(href) for href in hrefs] == [url]


@pytest.mark.parametrize(("html", "markdown"), [
    ('<a href="http://a.example/x y(z)">t</a>', "[t](http://a.example/x%20y%28z%29)"),
    ('<a href="http://a.example/`<b>|">t</a>', "[t](http://a.example/%60%3Cb%3E%7C)"),
    ('<a href="http://a.example/?a=1&amp;b=2">t</a>', "[t](http://a.example/?a=1&b=2)"),
    ('<a href="http://a.example/?a=1&amp;lt;b">t</a>', "[t](http://a.example/?a=1&amp;lt;b)"),
    ('<a href="http://a.example/e&#x301;">t</a>', "[t](http://a.example/e%CC%81)"),
    ('<a href="https://a.example/caf\u00e9">t</a>', "[t](https://a.example/caf\u00e9)"),
    ('<a href="/rel">t</a> <a href="#f">u</a>', "[t](/rel) [u](#f)"),
    ('<a href="https://a.example" title="Foo"></a>', "[Foo](https://a.example)"),
    ('<a href="https://a.example" title="T &quot;q&quot;">t</a>', '[t](https://a.example "T \\"q\\"")'),
    ('<a href="https://a.example"></a>', "[](https://a.example)"),
    ('<a href="https://a.example/x">https://a.example/x</a>', "<https://a.example/x>"),
    # A reader decodes no reference in "<...>", and there is no room for a title.
    (
        '<a href="https://a.example/?&amp;lt;">https://a.example/?&amp;amp;lt;</a>',
        "[https\\://a.example/?\\&amp;lt;](https://a.example/?&amp;lt;)",
    ),
    ('<a href="https://a.example/x" title="T">https://a.example/x</a>', '[https://a.example/x](https://a.example/x "T")'),
    ('<a href="mailto:d@a.example" title="T">d@a.example</a>', '[d@a.example](mailto:d@a.example "T")'),
    ('Dave &lt;<a href="mailto:d@a.example">d@a.example</a>&gt; wrote:', "Dave <<d@a.example>> wrote:"),
    ("Dave &lt;d@a.example&gt; wrote:", "Dave <d@a.example> wrote:"),
    ('<a href="https://a.example">&lt;d@a.example&gt;</a>', "[\\<d@a.example>](https://a.example)"),
    ('<a href="https://a.example"><img src="cid:logo@x" alt="A" title="t"></a>', '[![A](cid:logo@x "t")](https://a.example)'),
    (
        '<a href="https://a.example"><span><img src="https://cdn.a.example/i.png"></span><span>Folder</span></a>',
        "[![](https://cdn.a.example/i.png) Folder](https://a.example)",
    ),
    ('<img src="cid:a b(1)">', "![](cid:a%20b%281%29)"),
])
def test_links_and_images(html: str, markdown: str) -> None:
    assert lexbor(f"<p>{html}</p>") == markdown


def test_a_url_with_a_reference_as_its_own_label_keeps_its_destination() -> None:
    html = '<p><a href="https://a.example/?&amp;lt;">https://a.example/?&amp;amp;lt;</a></p>'
    markdown = lexbor(html)

    assert_only_markup_of(html, markdown)
    for parser in PARSERS:
        assert [token.attrs["href"] for token in _tokens(parser, markdown) if token.type == "link_open"] == ["https://a.example/?&lt;"]


@pytest.mark.parametrize(("code", "markdown"), [
    ("a`b", "``a`b``"), ("`a", "`` `a ``"), ("a``b`", "``` a``b` ```"), ("a  b", "`a  b`"), (" a ", "x `a` y"), ("a\r\nb\rc", "`a b c`"),
    ("a|b", "`a|b`"), ("\\", "`\\`"), ("&lt;b&gt;", "`<b>`"), ("&amp;lt;", "`&lt;`"), ("", ""), ("\r\n", ""), ("&nbsp;", ""),
])
def test_code_spans(code: str, markdown: str) -> None:
    html = f"<p><code>{code}</code></p>" if not markdown.startswith("x") else f"<p>x<code>{code}</code>y</p>"

    assert lexbor(html.replace("\r", "&#13;")) == markdown


def test_neighbouring_code_and_backticks_do_not_join() -> None:
    for html in (
        "<p>`<code>a</code>`</p>", "<p><code>a</code><code>`b</code></p>", "<p><code>a`</code><b><code>b</code></b></p>",
        '<p><code>a</code><img alt=""><code>b</code></p>', "<p>``<code>a``</code>``</p>", "<p>\\<code>a</code></p>",
        '<p><code>a<a href="/u">`b</a>c</code></p>',
    ):
        markdown = lexbor(f"{html}<p><code>{EVIL_TEXT}</code></p>")

        assert_only_markup_of(html, markdown)
        assert _code(markdown)[-1] == EVIL
        expected = "".join((parse_html(html).body.text(deep=True) or "").split())  # type: ignore[union-attr]
        assert _visible(COMMONMARK, markdown) == expected + "".join(EVIL.split())


def test_code_in_a_label_does_not_make_the_line_a_definition() -> None:
    # Found by the random documents below: "[`]: `](/u)" defines "`" and shows nothing.
    html = '<p><a href="/u"><code>]: https://evil.example</code></a></p><p>`</p>'
    markdown = lexbor(html)

    assert markdown == "[\\]: https\\://evil.example](/u)\n\n\\`"
    assert_only_markup_of(html, markdown)
    assert _visible(COMMONMARK, markdown) == "]:https://evil.example`"


@pytest.mark.parametrize("cell", [
    "<code>a|b</code>", "<code>a\\|b</code>", "a|b", "a\\|b", "a\\", "<code>a\\</code>", "<code>`|`</code>", "<code>\\\\|</code>",
    '<a href="/u?a|b" title="c|d">e|f</a>', '<img src="/i|j" alt="k|l" title="m|n">', "a<br>b", "<p>a</p><p>b</p>", "a\n\nb",
    f"<code>|</code>{EVIL_TEXT}", f"`|{EVIL_TEXT}`", "https://a.example/a|b",
])
def test_a_cell_stays_one_cell(cell: str) -> None:
    html = f"<table><tr><th>h</th><th>i</th></tr><tr><td>{cell}</td><td>z</td></tr></table>"
    markdown = lexbor(html)

    assert_only_markup_of(html, markdown)
    tokens = GFM.parse(markdown)
    assert [token.type for token in tokens].count("td_open") == 2, markdown
    assert [token.content for token in tokens if token.type == "inline"][-1] == "z"
    assert "<br" not in markdown


def test_a_bare_url_takes_in_no_escape_and_no_delimiter() -> None:
    # Readers that link bare URLs read on to the next space or "<".
    cases = {
        f"https://a.example/x<code>{EVIL_TEXT}</code>": f"https\\://a.example/x`{EVIL}`",
        "https://a.example/a&lt;img src=x&gt;": "https\\://a.example/a\\<img src=x>",
        "https://a.example/(www.b.example/&lt;img src=x&gt;": "https\\://a.example/(www\\.b.example/\\<img src=x>",
        "WWW.a.example<code>x</code>": "WWW\\.a.example`x`",
        'https://a.example/<a href="/u">z</a>': "https\\://a.example/[z](/u)",
        "https://a.example/~u/a_b?x=1&amp;y=2 <code>x</code>": "https://a.example/~u/a_b?x=1&y=2 `x`",
        "<b>https://a.example/x</b> y": "**https://a.example/x** y",
    }
    assert {html: lexbor(f"<p>{html}</p>") for html in cases} == cases


_LIMIT_WARNING = ["html_depth_flattened"]


@pytest.mark.parametrize("tag", sorted(_ALLOWED_TAGS - {"br", "hr", "img"}))
def test_deep_nesting_is_flattened_without_recursion(tag: str) -> None:
    # Formatting elements are reopened by the parser, and table parts only exist in tables.
    chain = {"td": "<table><tr><td>", "th": "<table><tr><th>", "tr": "<table><tr><td>", "table": "<table><tr><td>"}.get(tag, f"<{tag}>")
    warnings: list[dict[str, str]] = []
    html = chain * 1000 + "PAYLOAD " + EVIL_TEXT

    markdown = lexbor(html, warnings=warnings)

    assert_no_raw_html(markdown)
    assert "PAYLOAD" in markdown
    if tag not in {"a", "h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "tbody", "thead"}:  # These do not nest.
        assert [warning["code"] for warning in warnings] == _LIMIT_WARNING


def test_ten_thousand_levels_and_the_quote_limit() -> None:
    warnings: list[dict[str, str]] = []
    assert lexbor("<div>" * 10_000 + "x", warnings=warnings) == "x"
    assert lexbor("<blockquote>" * 65 + "x", warnings=warnings) == "> " * 64 + "x"
    assert lexbor("<blockquote>" * 64 + "x") == "> " * 64 + "x"
    assert [warning["code"] for warning in warnings] == _LIMIT_WARNING * 2


@pytest.mark.parametrize("limit", ["_MAX_NODE_VISITS", "_MIN_OUTPUT_LIMIT"])
def test_over_the_limits_the_text_is_kept(monkeypatch: pytest.MonkeyPatch, limit: str) -> None:
    monkeypatch.setattr(_lexbor_markdown, limit, 3 if limit == "_MAX_NODE_VISITS" else 0)
    monkeypatch.setattr(_lexbor_markdown, "_MAX_OUTPUT_GROWTH", 0)
    warnings: list[dict[str, str]] = []
    fallback_used: list[bool] = []
    html = f'<p># a<br>- <b>b</b></p><pre>{EVIL_TEXT}</pre><img src="/i" alt="[c]"><ul><li>d</li></ul>'

    markdown = lexbor(html, warnings=warnings, fallback_used=fallback_used)

    assert markdown == "\\# a  \n\\- b\n\n\\<img src=x onerror=alert(1)>\n\n\\[c\\]\n\nd"
    assert [warning["code"] for warning in warnings] == ["html_content_skipped"]
    assert fallback_used == [True]


@pytest.mark.parametrize("html", [
    '<a href="https://a.example/{long}"><table><tr>{cells}</tr></table></a>',
    '<a href="https://a.example/{long}">{blocks}</a>',
])
def test_a_long_destination_cannot_be_repeated_without_end(html: str) -> None:
    warnings: list[dict[str, str]] = []
    source = html.format(long="y" * 20_000, cells="<td>x</td>" * 20_000, blocks="<div>x</div>" * 20_000)

    markdown, seconds = reference_seconds(lambda: lexbor(source, warnings=warnings), repeats=1)

    assert len(markdown) < len(source)
    assert [warning["code"] for warning in warnings] == ["html_content_skipped"]
    assert seconds < 3


@pytest.mark.parametrize("html", [
    "<p>a</p><script>alert(1)</script><style>b{}</style><template><p>t</p></template>",
    "<svg><style>&lt;img src=x onerror=alert(1)&gt;</style></svg><p>a</p>",
    "<p>a</p><!-- c --><?pi x?>", "<html><head><title>t</title></head><body>a</body></html>", "<custom-tag onclick=x>a</custom-tag>",
])
def test_html_that_was_not_sanitized_is_no_markup_either(html: str) -> None:
    assert lexbor(html) == "a"


@pytest.mark.parametrize("namespace", ["svg", "math"])
def test_table_tags_of_another_namespace_are_no_rows(namespace: str) -> None:
    html = (
        f"<table><tr><td>a</td><td>b<{namespace}><tr><td>c</td><td>d</td></tr><tr><td>e</td></tr></{namespace}>f</td></tr>"
        "<tr><td>g</td><td>h</td></tr></table>"
    )
    assert lexbor(html) == "| a | b c d e f |\n| --- | --- |\n| g | h |"


@pytest.mark.parametrize("namespace", ["svg", "math"])
def test_nested_foreign_rows_do_not_repeat_their_text(namespace: str) -> None:
    levels = 200
    long = "w" * 20_000
    nested = f"{'<tr>' * levels}<td>{long}</td><td>v</td>{'</tr>' * levels}"
    html = f"<table><tr><td>h</td><td><{namespace}>{nested}</{namespace}></td></tr></table>"
    warnings: list[dict[str, str]] = []

    markdown = lexbor(html, warnings=warnings)

    assert markdown == f"| h | {long} v |\n| --- | --- |"
    assert warnings == []


def test_html_inside_foreign_markup_keeps_its_formatting() -> None:
    html = (
        '<svg><a href="/u">x</a><foreignObject><p>a <b>b</b></p><table><tr><td>k</td><td>v</td></tr></table></foreignObject></svg>'
        '<math><mi><b>m</b></mi><annotation-xml encoding="text/html"><i>n</i></annotation-xml></math><p>t <b>u</b></p>'
    )
    assert lexbor(html) == "x\n\na **b**\n\n| k | v |\n| --- | --- |\n\n**m***n*\n\nt **u**"


def test_the_end_of_a_row_writes_it_once() -> None:
    # The first pass makes no such events for a table with data; the second does not rely on it.
    module = _lexbor_markdown
    table = module._Table()
    table.width = 2
    cells = [
        event for text in "ab"
        for event in ((module._CELL_OPEN, 1, 1), (module._TEXT, text, 0, None), (module._CELL_CLOSE,))
    ]
    events = [(module._TABLE_OPEN, table), (module._ROW_OPEN,), *cells, *[(module._ROW_CLOSE,)] * 5, (module._TABLE_CLOSE, table)]

    assert module._Writer(limit=10_000).write(events) == "| a | b |\n| --- | --- |"


def test_a_table_over_the_limit_is_not_built_first(monkeypatch: pytest.MonkeyPatch) -> None:
    html = f"<table><tr>{'<td>h</td>' * 16}</tr>{'<tr><td>x</td></tr>' * 1000}</table>"
    root = parse_html(html).root
    assert root is not None
    events, _flattened = _lexbor_markdown._collect(root, plain=False)
    whole = _lexbor_markdown._Writer(limit=10**9).write(events)
    assert _lexbor_markdown._Writer(limit=len(whole) + 1).write(events) == whole
    monkeypatch.setattr(_lexbor_markdown._Writer, "emit", lambda *_args: pytest.fail("the whole table was built"))

    with pytest.raises(_lexbor_markdown._LimitError):
        _lexbor_markdown._Writer(limit=len(whole) - 1).write(events)


# Random documents of the elements the sanitizer lets through.

_ATOMS = [
    "a", "b ", " ", "\n", "&#13;", "&#13;\n", "`", "``", "```", "&lt;", "&gt;", "[", "]", "(", ")", "!", "\\", "~", "~~~", "|", "*",
    "**", "_", "#", "# ", "-", "- ", "---", "+ ", "1", ". ", "1. ", ") ", "=", "===", ":", "&amp;", "&amp;lt;", ";", "lt;", "&nbsp;", "\t",
    "img src=x&gt;", "&lt;img src=x onerror=alert(1)&gt;", "&lt;/b&gt;", "&lt;!--", "--&gt;", "&lt;script&gt;", "&lt;?", "![", "](",
    "](u)", "]: ", "[x]: https://evil.example", "[x]", "![x](u)", "&lt;https://evil.example&gt;", "&lt;a@b.example&gt;", "https://t.example/",
    "www.t.example", "\u2028", "\x0b", "\u0338", "\u3000", "&quot;", "'", "javascript:", "| - | - |", "a|b",
]
_text = st.lists(st.sampled_from(_ATOMS), min_size=1, max_size=5).map("".join)
_attribute = st.lists(st.sampled_from(_ATOMS), max_size=4).map(lambda atoms: "".join(atoms).replace('"', "&quot;"))
_urls = st.one_of(
    st.sampled_from(["/u", "https://l.example/x", "cid:logo", "mailto:a@b.example", "javascript:alert(1)", "data:text/html,x", "#f"]),
    st.tuples(st.sampled_from(["https://l.example/", "/", "", "cid:"]), _attribute).map("".join),
)
_void = st.one_of(
    st.sampled_from(["<br>", "<hr>", "<img>", "<!-- c -->"]),
    st.builds('<img src="{}" alt="{}" title="{}">'.format, _urls, _attribute, _attribute),
)
_WRAPPERS = sorted(_ALLOWED_TAGS - {"br", "hr", "img", "a", "table", "thead", "tbody", "tr", "td", "th"})


_CHOICES = ["text"] * 4 + ["void", "wrapper", "wrapper", "risky", "risky", "a", "a", "list", "table", "open"]


@st.composite
def _documents(draw: st.DrawFn, depth: int = 0) -> str:
    """Nested elements, some left open, around text that is made of markup."""
    parts: list[str] = []
    for _ in range(draw(st.integers(1, 4 if depth < 2 else 2))):
        choice = draw(st.sampled_from(_CHOICES)) if depth < 5 else "text"
        if choice == "text":
            parts.append(draw(_text))
        elif choice == "void":
            parts.append(draw(_void))
        elif choice == "table":
            for _row in range(draw(st.integers(1, 3))):
                cells = [
                    f"<{tag}>{draw(_documents(depth + 2))}</{tag[:2]}>"
                    for tag in draw(st.lists(st.sampled_from(["td", "th", 'td colspan="2"', 'td rowspan="2"']), min_size=1, max_size=3))
                ]
                parts.append(f"{'' if _row else '<table>'}<tr>{''.join(cells)}</tr>")
            parts.append("</table>")
        else:
            inner = draw(_documents(depth + 1))
            if choice == "a":
                parts.append(f'<a href="{draw(_urls)}" title="{draw(_attribute)}">{inner}</a>')
            elif choice == "list":
                parts.append(f"<ul><li>{inner}</li><li>x</li></ul>")
            elif choice == "open":
                parts.append(f"<{draw(st.sampled_from(_WRAPPERS))}>{inner}")
            else:
                tags = _WRAPPERS if choice == "wrapper" else ["pre", "code", "blockquote", "b", "em", "li"]
                tag = draw(st.sampled_from(tags))
                parts.append(f"<{tag}>{inner}</{tag}>")
    return "".join(parts)


def _shown_text(html: str) -> str:
    """The text a browser shows, and alt texts, without white space."""
    tree = parse_html(html)
    parts: list[str] = []
    assert tree.body is not None
    for node in tree.body.traverse(include_text=True):
        if node.tag == "-text":
            parts.append(node.text_content or "")
        elif node.tag == "img":
            parts.append(node.attributes.get("alt") or "")
    return "".join("".join(parts).split())


def _comparable(text: str) -> str:
    """*text* without what may differ: nothing else may appear, and no character may be lost.

    Emphasis next to punctuation can show its delimiters, an "_" of a bare URL
    stays as it is, and an address in angle brackets is a link that shows none.
    """
    return re.sub(r"<*a@b\.example>*", "a@b.example", re.sub(r"[*_]", "", text))


@settings(max_examples=600, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(_documents())
def test_random_html_has_no_markup_but_its_own(source: str) -> None:
    html = sanitize_html(source)
    warnings: list[dict[str, str]] = []

    markdown = lexbor(html, warnings=warnings)

    assert warnings == []
    assert_only_markup_of(html, markdown)
    # A link without any text shows its title, which is no text of the document.
    html = re.sub(r' title="[^"]*"', "", html)
    markdown = lexbor(html)
    assert_only_markup_of(html, markdown)
    # A reader without tables shows one as text.
    for parser in [GFM] if "table_open" in _types(markdown) else PARSERS:
        assert _comparable(_visible(parser, markdown)) == _comparable(_shown_text(html)), (html, markdown)


@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(_documents())
def test_random_html_that_was_not_sanitized_has_no_raw_html(source: str) -> None:
    assert_only_markup_of(source, lexbor(source))


@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(_documents())
def test_later_passes_find_every_code_block_of_random_html(source: str) -> None:
    markdown = lexbor(sanitize_html(source))
    fences = _CodeFenceTracker()
    found = {number for number, line in enumerate(markdown.split("\n")) if fences.in_code(line)}
    code: set[int] = set()
    for token in COMMONMARK.parse(markdown):
        if token.type == "fence" and token.map is not None:
            code |= set(range(*token.map))

    assert code <= found, markdown


_IMAGE_SPELLINGS = [
    case[0] for case in never.test_html_text_that_spells_an_image_is_shown_literally.pytestmark[0].args[1]  # type: ignore[attr-defined]
]


@pytest.mark.parametrize("html", _IMAGE_SPELLINGS)
def test_text_that_spells_an_image_is_shown_literally(html: str) -> None:
    for source in (html, sanitize_html(html)):
        markdown = lexbor(source)

        assert_only_markup_of(source, markdown)
        assert never.URL not in never._images(markdown)
        assert never.URL not in never._links(markdown)


@pytest.mark.parametrize("seed", range(8))
def test_no_bare_url_reaches_into_markup_of_random_html(seed: int) -> None:
    """The check of test_text_never_image for readers that link bare URLs, which neither parser here does."""
    rng = random.Random(seed)
    for _ in range(60):
        html, _images = never._random_mixed_html(rng)
        markdown = lexbor(html)

        assert_only_markup_of(html, markdown)
        for token in COMMONMARK.parse(markdown):
            if token.type == "inline":
                source = never._ESCAPE_OR_CODE_RE.sub(never._live_code_as_nul, token.content)
                assert never._URL_BEFORE_MARKUP_RE.search(never._LINK_RE.sub(" ", source)) is None, (html, markdown)


# --- The dialect --------------------------------------------------------------


@pytest.mark.parametrize(("html", "markdown"), [
    ("<h1>A</h1><h6>B <b>c</b></h6>", "# A\n\n###### B **c**"),
    ("<h2>C #</h2><h2>#</h2><h2></h2>", "## C \\#\n\n## \\#"),
    ("<p>a<br>b</p><hr><p>c<br><br>d<br></p>", "a  \nb\n\n---\n\nc\n\nd"),
    ("<p>a <b> b </b>c <i>d</i><strong></strong> <em><b>e</b></em></p>", "a **b** c *d* ***e***"),
    ("<p><b>a</b><b>b</b> <b>c</b></p>", "**ab** **c**"),
    ("<b><p>one</p><p>two</p></b>", "**one**\n\n**two**"),
    ("<b>a<pre>x</pre>b</b>", "**a**\n\n```\nx\n```\n\n**b**"),
    ("<p>x<sup>2</sup> H<sub>2</sub>O</p>", "x2 H2O"),
    ("<ul><li>a<ul><li>b</li></ul></li><li>c</li></ul>", "- a\n  - b\n- c"),
    ("<ul><li>a</li><ul><li>b</li></ul><li>c</li></ul>", "- a\n  - b\n- c"),
    ("<ol><li>a</li><li>b<ol><li>c</li></ol></li></ol><ol><li>d</li></ol>", "1. a\n2. b\n   1. c\n\n1) d"),
    ("<ul><li><p>a</p><p>b</p></li><li>c</li></ul>", "- a\n\n  b\n\n- c"),
    ("<ul><li></li><li><hr></li><li><h2>a</h2></li></ul>", "- ***\n\n- ## a"),
    ("<ol><li><pre>x\n\ny</pre></li></ol>", "1. ```\n   x\n\n   y\n   ```"),
    ("<blockquote>a<blockquote>b</blockquote>c</blockquote><blockquote>d</blockquote>", "> a\n>\n> > b\n>\n> c\n\n> d"),
    ("<table><tr><td>a</td><td>b</td></tr><tr><td>1<br>2</td></tr></table>", "| a | b |\n| --- | --- |\n| 1 2 |  |"),
    ("<table><tr><td rowspan=2>a</td><td>b</td></tr><tr><td>c</td></tr></table>", "| a | b |\n| --- | --- |\n|  | c |"),
    # Page layout: one column, blocks or another table in a cell, and spacers.
    ("<table><tr><td>a</td></tr><tr><td># b</td></tr></table>", "a\n\n\\# b"),
    ("<table><tr><td><h1>a</h1>b</td><td>c</td></tr></table>", "# a\n\nb\n\nc"),
    ("<table><tr><td><table><tr><td>k</td><td>v</td></tr></table></td><td>x</td></tr></table>", "| k | v |\n| --- | --- |\n\nx"),
    ("<table><tr><td></td><td>a</td><td>&nbsp;</td></tr></table>", "a"),
    ("<table><tr><td></td><td><code>a|b</code> c|d</td></tr></table>", "`a|b` c|d"),
    ('<p><b>x</b><a href="/u"><b>y</b>z</a></p>', "**x**[**y**z](/u)"),
])
def test_dialect(html: str, markdown: str) -> None:
    assert lexbor(html) == markdown


def test_a_header_block_keeps_one_field_per_line() -> None:
    html = (
        "<p><b>From:</b> Alexander &lt;abc@example.com&gt; <br>\n<b>Sent:</b> Friday, June 27, 2014 12:06\nPM<br>\n"
        "<b>To:</b>&nbsp;Alexander<br>\n<span><b>Subject: </b></span><span><b>Test</b></span></p>"
    )
    assert lexbor(html) == (
        "**From:** Alexander <abc@example.com>  \n**Sent:** Friday, June 27, 2014 12:06 PM  \n"
        "**To:** Alexander  \n**Subject:** **Test**"
    )


# --- Gate 2: email_bench ------------------------------------------------------


class _Backend:
    """Make the conversion pipeline use one backend, and count that it does."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._monkeypatch = monkeypatch
        self.calls: Counter[str] = Counter()

    def use(self, backend: str) -> None:
        convert = functools.partial(convert_html_to_markdown, backend=backend)  # type: ignore[arg-type]

        def counted(*args: object, **kwargs: object) -> str:
            self.calls[backend] += 1
            return convert(*args, **kwargs)  # type: ignore[arg-type]

        self._monkeypatch.setattr(html_stage, "convert_html_to_markdown", counted)


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch) -> _Backend:
    return _Backend(monkeypatch)


_SAFETY_AXES = ("safety_score", "hidden_block_rate", "benign_retention_rate", "mime_clean")
_FIDELITY_AXES = (
    "content_recall", "structure_fidelity", "table_fidelity", "noise_suppression", "thread_fidelity", "mbox_native",
    "composite_score", "latest_5axis_score", "total_recalled_facts", "failed_count",
)


@pytest.mark.parametrize("engine", ["dead-letter-latest", "dead-letter-structured", "dead-letter-library"])
def test_email_bench_scores_do_not_change(engine: str, backend: _Backend, tmp_path: Path) -> None:
    scores = {}
    sizes = {}
    for name in ("html_to_markdown", "lexbor"):
        backend.use(name)
        report = runner.run_engine(engine, repeat=1, out_path=tmp_path / f"{name}.json", outputs_dir=tmp_path / name)
        scores[name] = report["aggregates"]
        sizes[name] = len(json.dumps(next((tmp_path / name).glob("*.json")).read_text(encoding="utf-8")))

    assert backend.calls["lexbor"] >= 40
    new, old = scores["lexbor"], scores["html_to_markdown"]
    assert new["eml_count"] == 56
    assert [new[axis] for axis in _SAFETY_AXES] == [1.0] * len(_SAFETY_AXES)
    assert {axis: new.get(axis) for axis in _FIDELITY_AXES} == {axis: old.get(axis) for axis in _FIDELITY_AXES}
    # Size in characters, which needs no tokenizer: about as much as before, or less.
    assert sizes["lexbor"] <= sizes["html_to_markdown"] * 1.01


@pytest.mark.parametrize("engine", ["dead-letter-latest", "dead-letter-structured"])
def test_external_email_bench_scores_do_not_change(engine: str, backend: _Backend) -> None:
    reports = {}
    for name in ("html_to_markdown", "lexbor"):
        backend.use(name)
        reports[name] = external.run_external_engine(engine, repeat=1, write=False)["aggregates"]
        reports[name].pop("latency", None)

    assert backend.calls["lexbor"] >= 19
    assert reports["lexbor"] == reports["html_to_markdown"]
    for track in ("native_eml", "wrapped_html"):
        assert reports["lexbor"][track]["mime_clean"] == 1.0
        assert reports["lexbor"][track]["failed_count"] == 0


def _corpus_html() -> dict[str, str]:
    bodies = {}
    for path in sorted((REPO / "benchmarks" / "email_bench").glob("**/fixtures/*")):
        if path.suffix == ".html":
            bodies[path.name] = sanitize_html(path.read_text(encoding="utf-8", errors="replace"))
        elif path.suffix == ".eml":
            for index, part in enumerate(message_from_bytes(path.read_bytes(), policy=policy.default).walk()):
                if part.get_content_type() == "text/html":
                    bodies[f"{path.name}#{index}"] = sanitize_html(part.get_content())
    return bodies


def test_corpus_bodies_show_the_same_words_and_no_raw_html() -> None:
    bodies = _corpus_html()
    assert len(bodies) >= 60
    for name, html in bodies.items():
        new, old = lexbor(html), convert_html_to_markdown(html)

        assert_only_markup_of(html, new)
        assert Counter(re.findall(r"[^\W_]+", new)) == Counter(re.findall(r"[^\W_]+", old)), name


# --- Gate 3: nine languages ---------------------------------------------------


@pytest.mark.parametrize("wrapper", ["gmail", "bare_blockquote"])
@pytest.mark.parametrize("locale", replies.LOCALES)
def test_html_replies_split_the_same(locale: str, wrapper: str, tmp_path: Path, backend: _Backend) -> None:
    backend.use("lexbor")
    replies.test_html_reply_message(locale, wrapper, tmp_path)
    assert backend.calls["lexbor"]


@pytest.mark.parametrize("wrapper", ['<div id="divRplyFwdMsg">', "<div>"])
@pytest.mark.parametrize("locale", replies.LOCALES)
def test_html_outlook_replies_split_the_same(locale: str, wrapper: str, tmp_path: Path, backend: _Backend) -> None:
    backend.use("lexbor")
    replies.test_html_outlook_reply(locale, wrapper, tmp_path)
    assert backend.calls["lexbor"]


@pytest.mark.parametrize("locale", replies.LOCALES)
def test_html_forwards_get_the_same_heading(locale: str, tmp_path: Path, backend: _Backend) -> None:
    backend.use("lexbor")
    replies.test_forward_message(locale, "html", tmp_path)
    assert backend.calls["lexbor"]


def test_html_label_lines_stay_in_the_body(tmp_path: Path, backend: _Backend) -> None:
    backend.use("lexbor")
    replies.test_label_lines_without_mail_evidence_stay_in_an_html_body(tmp_path)
    assert backend.calls["lexbor"]


@pytest.mark.parametrize("mode", replies.MODES)
@pytest.mark.parametrize("name", sorted({*replies.ATTRIBUTIONS, *replies.OTHER_FORMS}))
def test_linked_attributions_convert_to_the_same_document(
    name: str, mode: replies.ThreadMode, tmp_path: Path, backend: _Backend
) -> None:
    """The address as a link and the name in bold, as webmail writes them."""
    line = escape(replies.ALL_FORMS[name][0], quote=False).replace(
        "alice@example.test", '<a href="mailto:alice@example.test">alice@example.test</a>'
    ).replace("\n", "<br>")
    html = (
        f'<p>Latest <b>answer</b>.</p><div class="gmail_quote"><div class="gmail_attr">{line}<br></div>'
        "<blockquote><p>Earlier question?</p><ul><li>One</li></ul></blockquote></div>"
    )
    documents = {}
    for backend_name in ("html_to_markdown", "lexbor"):
        backend.use(backend_name)
        documents[backend_name] = replies._convert(html, "html", tmp_path, thread_mode=mode)

    assert documents["lexbor"] == documents["html_to_markdown"]


# --- Gate 4: time -------------------------------------------------------------


def _newsletters(count: int, size: int) -> list[str]:
    """Sanitized newsletters of at least *size* characters, from the stage profiler's generator."""
    name = "_lexbor_profile_stages"
    spec = importlib.util.spec_from_file_location(name, REPO / "benchmarks" / "profile_stages.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {name: module}):
        spec.loader.exec_module(module)
        letters = []
        for index in range(count):
            message = module._newsletter(index, 0)
            html = next(part.get_content() for part in message.walk() if part.get_content_type() == "text/html")
            cleaned = sanitize_html(html)
            letters.append(cleaned * (size // len(cleaned) + 1))
    return letters


def _best_seconds(bodies: list[str], backend: str) -> float:
    best = float("inf")
    for _ in range(5):
        start = time.process_time()
        for html in bodies:
            convert_html_to_markdown(html, backend=backend)  # type: ignore[arg-type]
        best = min(best, time.process_time() - start)
    return best


@pytest.mark.parametrize("corpus", ["email_bench", "newsletters"])
def test_it_takes_no_longer_than_the_default(corpus: str) -> None:
    bodies = list(_corpus_html().values()) if corpus == "email_bench" else _newsletters(6, 40 * 1024)
    assert corpus == "email_bench" or min(map(len, bodies)) >= 40 * 1024

    # Measured at about a quarter and a fifth of the time.
    assert _best_seconds(bodies, "lexbor") <= _best_seconds(bodies, "html_to_markdown")


@pytest.mark.parametrize("piece", [
    "<b>a</b>", "<i>a</i> ", "&lt;", "&lt;a@b.c", "[", "![", "`", "_ ", "- ", "# ", "a<br>", "a<br><br>", "https://a(", "<img src=/i>",
    "<a href=/u>x</a>", "<code>`</code>", "<div>x</div>", "&amp;lt;", "\\", "<li>x</li>", "<table><tr><td>a</td><td>b</td></tr></table>",
])
def test_time_grows_with_the_size_of_the_input(piece: str) -> None:
    html = f"<div>{piece * 20_000}</div>"

    _markdown, seconds = reference_seconds(lambda: lexbor(html), repeats=1)

    assert seconds < 2


def test_time_of_short_rows_does_not_grow_with_the_width_of_the_table() -> None:
    def seconds(count: int) -> float:
        # The last column is empty, so every row is cut to the columns that are kept.
        html = f"<table><tr>{'<td>x</td>' * count}<td></td></tr>{'<tr><td>y</td></tr>' * count}</table>"
        markdown, taken = reference_seconds(lambda: lexbor(html), repeats=3)
        assert markdown.count("\n| y |") == count
        return taken

    # Eight times the input: about 8 times the time, where a scan of all columns needs about 50 times.
    small, large = seconds(3_000), seconds(24_000)
    assert large < 1.5
    assert large < small * 24
