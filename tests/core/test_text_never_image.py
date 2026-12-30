"""Text a sender wrote is never a live Markdown image; only an img element is."""

from __future__ import annotations

import base64
import random
import re
import time
from email.message import EmailMessage
from html import escape
from pathlib import Path

import html_to_markdown
import pytest
from html_to_markdown import ConversionOptions
from markdown_it import MarkdownIt

from dead_letter.core import ConvertOptions, convert, convert_to_bundle, html_to_markdown_adapter
from dead_letter.core import _pipeline as pipeline_mod
from dead_letter.core.html_to_markdown_adapter import convert_html_to_markdown
from dead_letter.core.plain_fences import escape_plain_text
from dead_letter.core.render import attached_message_header

URL = "https://t.example/p.gif"
_PNG = b"\x89PNG\r\n\x1a\n" + bytes(32)
_DATA_URI = "data:image/png;base64," + base64.b64encode(_PNG).decode()

# What the adapter passes on, to compare with the bare converter.
_CONVERTER_OPTIONS = ConversionOptions(
    heading_style="atx",
    code_block_style="backticks",
    output_format="markdown",
    list_indent_width=2,
    bullets="-",
    escape_misc=False,
)


def _renderers() -> list[MarkdownIt]:
    renderers = [MarkdownIt("commonmark"), MarkdownIt("js-default")]
    for renderer in renderers:
        renderer.validateLink = lambda _url: True  # type: ignore[method-assign]
    return renderers


_RENDERERS = _renderers()


def _inline(renderer: MarkdownIt, markdown: str) -> list:
    return [child for token in renderer.parse(markdown) for child in token.children or []]


def _images(markdown: str) -> list[str]:
    """Image destinations; every renderer must agree on them."""
    seen = [
        [str(token.attrs["src"]) for token in _inline(renderer, markdown) if token.type == "image"]
        for renderer in _RENDERERS
    ]
    assert seen[0] == seen[1], markdown
    return seen[0]


def _links(markdown: str) -> list[str]:
    return [
        str(token.attrs["href"])
        for token in _inline(_RENDERERS[0], markdown)
        if token.type == "link_open"
    ]


def _visible(markdown: str) -> str:
    """Rendered characters without white space, image alt text left out."""
    parts: list[str] = []
    for token in _RENDERERS[0].parse(markdown):
        if token.type in ("fence", "code_block"):
            parts.append(token.content)
        parts += (child.content for child in token.children or [] if child.type in ("text", "code_inline"))
    return "".join("".join(parts).split())


def _squash(text: str) -> str:
    return "".join(text.split())


def _body(path: Path) -> str:
    return path.read_text(encoding="utf-8").split("---\n", 2)[2].strip()


def _message(content: str, subtype: str, *, logo: bool = False) -> EmailMessage:
    message = EmailMessage()
    message["From"] = "sender@example.com"
    message["Subject"] = "hello"
    message.set_content(content, subtype=subtype)
    if logo:
        message.add_related(_PNG, "image", "png", cid="<logo>", filename="logo.png", disposition="inline")
    return message


def _convert(tmp_path: Path, message: EmailMessage, **options: object) -> str:
    # The inline part is named "logo", which signature-image stripping would remove.
    options = {"strip_signature_images": False, **options}
    source = tmp_path / "m.eml"
    source.write_bytes(message.as_bytes())
    result = convert(source, output=tmp_path / "m.md", options=ConvertOptions(**options))  # type: ignore[arg-type]
    assert result.success, result.error
    assert result.output is not None
    body = _body(result.output)
    result.output.unlink()
    return body


@pytest.mark.parametrize(
    ("html", "visible"),
    [
        (f"<p>![x]({URL})</p>", f"![x]({URL})"),
        (f"<p>!<span>[x]({URL})</span></p>", f"![x]({URL})"),
        (f"<p>!<b>[x]({URL})</b></p>", f"![x]({URL})"),
        (f"<p><b>!</b>[x]({URL})</p>", f"![x]({URL})"),
        (f"<p><b><i>!</i></b><i>[x]({URL})</i></p>", f"![x]({URL})"),
        (f"<p>![x<span>](</span>{URL})</p>", f"![x]({URL})"),
        (f"<p>&#33;&#91;x]({URL})</p>", f"![x]({URL})"),
        (f"<p>![a [b](https://b.example)]({URL})</p>", f"![a[b](https://b.example)]({URL})"),
        (f"<p>[![x]({URL})](https://b.example)</p>", None),
        (f"<b><pre>a\n![x]({URL})</pre></b>", f"a![x]({URL})"),
        (f"<code><pre>a\n![x]({URL})</pre></code>", f"a![x]({URL})"),
        (f"<table><tr><td>a<pre>\n\n![x]({URL})</pre></td></tr></table>", None),
        (f"<table><tr><td><table><tr><td>a</td></tr></table><code>![x]({URL})|</code></td></tr></table>", None),
        (f"<ul><li><pre>a\n![x]({URL})</pre></li></ul>", f"a![x]({URL})"),
        (f"<b>a<pre><br></pre></b>b<pre>![x]({URL})</pre>", f"ab![x]({URL})"),
        (f"<p>[r]('<code>) ![x]({URL})</code></p>", f"[r]('![x]({URL})".replace("'", "')")),
        (f"<p>[r]('<code>) ![x]({URL})</code><img src='' alt=''></p>", None),
        (f"<ul><li>1. <pre>![x]({URL})</pre></li></ul>", None),
        (f"<ul><li><sup>-</sup> <pre>![x]({URL})</pre></li></ul>", None),
        (f"<p>a<br>1. </p><ul><li><pre>![x]({URL})</pre></li></ul>", None),
        (f"<ul><li><table><tr><td>a</td></tr></table>b<code>![x]({URL})|</code></li></ul>", None),
        (f"<p>a|b<br>-|-<br><code>![x]({URL})</code><code>|c</code></p>", None),
        (f"<h2>![x]({URL})</h2>", f"![x]({URL})"),
        (f"<ul><li>![x]({URL})</li></ul>", f"![x]({URL})"),
        (f"<blockquote>![x]({URL})</blockquote>", f"![x]({URL})"),
        (f"<table><tr><td>![x]({URL})</td></tr></table>", None),
        (f"<p>\\![x]({URL})</p>", f"\\![x]({URL})"),
        (f"<p>\\\\![x]({URL})</p>", f"\\\\![x]({URL})"),
        (f"<p>!\\[x]({URL})</p>", f"!\\[x]({URL})"),
        (f"<p>!\\\\[x]({URL})</p>", f"!\\\\[x]({URL})"),
        (f"<p>!\\<span>[x]({URL})</span></p>", f"!\\[x]({URL})"),
        (f"<p>\\<b>!</b>[x]({URL})</p>", f"\\![x]({URL})"),
        (f"<p>`![x]({URL})`</p>", f"`![x]({URL})`"),
        (f"<p>``<code>![x]({URL})</code></p>", f"``![x]({URL})"),
        (f"<p>a ` b <code>![x]({URL})</code></p>", f"a`b![x]({URL})"),
        (f"<p><code>a`![x]({URL})`b</code></p>", f"a`![x]({URL})`b"),
        (f"<p>\\<code>![x]({URL})</code></p>", f"\\![x]({URL})"),
        (f"<pre>![x]({URL})</pre><p>z</p>", f"![x]({URL})z"),
        (f"<p>a | b<br>--|--<br><code>c|![x]({URL})</code></p>", None),
        (f'<h1><img src="u" alt="![x]({URL})"></h1>', f"![x]({URL})"),
        (f"<p><code>`a</code><code>![x]({URL})</code></p>", f"`a![x]({URL})"),
        (f"<p><code>`a</code><b></b><code><kbd>![x]</kbd>({URL})</code></p>", f"`a![x]({URL})"),
        (f'<h1><img src="u" alt="&lt;img src={URL}&gt;"></h1>', f"<imgsrc={URL}>"),
        (f'<p>!<a name="n">[x]({URL})</a></p>', f"![x]({URL})"),
    ],
)
def test_html_text_that_spells_an_image_is_shown_literally(html: str, visible: str | None) -> None:
    markdown = convert_html_to_markdown(html)

    assert _images(markdown) == []
    assert URL not in _links(markdown)
    assert "<img" not in "".join(token.content for token in _inline(_RENDERERS[0], markdown) if token.type == "html_inline")
    if visible is not None:
        assert _visible(markdown) == visible


_EMPTY_ELEMENTS = [
    "<img>", "<img src=''>", "<img alt=''>", "<!-- c -->", "<wbr>", "<script>s</script>", "<template>t</template>",
    "<input value='v'>", "<object></object>", "<a></a>", "<span></span>", "<code></code>", "<b></b>",
]


@pytest.mark.parametrize("empty", _EMPTY_ELEMENTS)
def test_elements_that_convert_to_nothing_do_not_hide_an_image_opener(empty: str) -> None:
    text = convert_html_to_markdown(f"<div>!{empty}[x]({URL})</div>")
    link = convert_html_to_markdown(f'<div>Hi!{empty}<a href="{URL}">x</a></div>')
    code = convert_html_to_markdown(f"<div><code>!{empty}[x]({URL})</code><code>&#96;</code></div>")

    assert _images(text) == _images(link) == _images(code) == []
    assert _links(text) == _links(code) == []
    assert _links(link) == [URL]
    assert _visible(text) == f"![x]({URL})"
    assert _visible(code) == f"![x]({URL})`"


@pytest.mark.parametrize("body", [f"!{{}}[x]({URL})", f"<code>!{{}}[x]({URL})</code><code>&#96;</code>"])
def test_images_and_elements_removed_on_the_way_do_not_hide_an_image_opener(tmp_path: Path, body: str) -> None:
    removed = [
        '<img src="https://b.example/open.gif" width="1" height="1">', "<svg><path d=''/></svg>",
        "<iframe src='https://b.example'></iframe>", "<video src='https://b.example'></video>", "<style>p{}</style>",
    ]
    for element in removed:
        markdown = _convert(
            tmp_path, _message(f"<p>{body.replace('{}', element)}</p>", "html"),
            strip_tracking_pixels=True, strip_signature_images=True,
        )

        assert _images(markdown) == [], element
        assert _links(markdown) == [], element


# markdown-it-py has no bare-URL links here (they need linkify-it-py), so these
# compare the exact output: a bare URL takes in backticks and backslashes.
@pytest.mark.parametrize(
    ("html", "markdown"),
    [
        (f"<p>see https://t.example/a<code>[y] ![x]({URL})</code></p>", f"see https\\://t.example/a`[y] ![x]({URL})`"),
        (f"<p>HTTP://t.example<b><code>![x]({URL})</code></b></p>", f"HTTP\\://t.example**`![x]({URL})`**"),
        ("<p>ftp://t.example/*<code>q`</code></p>", "ftp\\://t.example/\\*`` q` ``"),
        ('<p>Www.t.example<code>&lt;img src="u"&gt;</code></p>', 'Www\\.t.example`<img src="u">`'),
        ('<p>https://t.example/a&lt;img src="u"&gt;</p>', 'https://t.example/a&lt;img src="u">'),
        ('<p>https://t.example/a&lt;<b></b>img src="u"&gt;</p>', 'https://t.example/a&lt;img src="u">'),
        ('<p>https://t.example/(&lt;)&lt;img src="u"&gt;</p>', 'https://t.example/(<)&lt;img src="u">'),
        (f"<p>https://t.example/<a href='u'>z</a><code>![x]({URL})</code></p>", f"https\\://t.example/[z](u)`![x]({URL})`"),
        (f"<p>https://t.example/a<img alt='x'><code>![x]({URL})</code></p>", f"https\\://t.example/a![x](<>)`![x]({URL})`"),
        ("<p><a href='https://t.example/c'>```</a>&lt;img src=\"u\"&gt;</p>", '[\\`\\`\\`](https://t.example/c)&lt;img src="u">'),
        # A URL in a label with an open "(" goes on past the label for some readers.
        (
            f"<p><a href='https://t.example/c)'>https://t.example/(a</a><code>![x]({URL})</code></p>",
            f"[https\\://t.example/(a](https://t.example/c\\))`![x]({URL})`",
        ),
        # Text cannot close the label of a link early and leave its address as text.
        (
            f"<p><a href='https://t.example/c'>](u)<img src='r' alt='['></a><code>![x]({URL})</code></p>",
            f"[\\](u)![\\[](r)](https://t.example/c)`![x]({URL})`",
        ),
        # White space or a link before the code ends the URL; a "<" before code is escaped so the URL is unlinked.
        (f"<p>https://t.example/a <code>![x]({URL})</code></p>", f"https://t.example/a `![x]({URL})`"),
        (f"<p>https://t.example/a<br><code>![x]({URL})</code></p>", f"https://t.example/a  \n`![x]({URL})`"),
        (f"<p>https://t.example/a&lt;<code>![x]({URL})</code></p>", f"https\\://t.example/a\\<`![x]({URL})`"),
        (f"<p><a href='https://b.example'>https://b.example</a><code>![x]({URL})</code></p>", f"<https://b.example>`![x]({URL})`"),
        (f"<p><a href='https://b.example'>www.b.example</a><code>![x]({URL})</code></p>", f"[www.b.example](https://b.example)`![x]({URL})`"),
        ('<p>see https://t.example/a &lt;img src="u"&gt;</p>', 'see https://t.example/a \\<img src="u">'),
    ],
)
def test_a_bare_url_cannot_take_in_an_escape_or_a_code_delimiter(html: str, markdown: str) -> None:
    assert convert_html_to_markdown(html) == markdown


@pytest.mark.parametrize(
    ("text", "markdown"),
    [
        (f"see https://t.example/a`![x]({URL})`", f"see https\\://t.example/a`![x]({URL})`"),
        (f"WWW.t.example`![x]({URL})`", f"WWW\\.t.example`![x]({URL})`"),
        (f"www.t.example `![x]({URL})`", f"www.t.example `![x]({URL})`"),
    ],
)
def test_a_bare_url_in_plain_text_cannot_take_in_a_code_delimiter(text: str, markdown: str) -> None:
    assert escape_plain_text(text) == markdown


@pytest.mark.parametrize(
    ("html", "markdown"),
    [
        # Code away from a backtick stays code, and its brackets never go live.
        (f"<p><code>[x]({URL})</code></p><p><code>a&#96;b</code></p><img src='i'>", f"`[x]({URL})`\n\n``a`b``\n\n![](i)"),
        (f"<h2><img src='https://r.example/i.png' alt='x\\'><code>![x]({URL})</code></h2>", f"## x\\\\`![x]({URL})`"),
        (f"<h2><img src='u' alt='!'>[x]({URL})</h2>", f"## !\\[x\\]({URL})"),
        (f"<h2><img src='u' alt='!'><a href='{URL}'>x</a></h2>", f"## \\![x]({URL})"),
        (f"<h2><img src='u' alt='&#96;'><code>![x]({URL})</code></h2>", f"## \\``![x]({URL})`"),
        ('<p>&#96;<code>&lt;img src="u"&gt;</code></p>', '\\``<img src="u">`'),
        ("<p>&#96;<code>&lt;/b&gt;</code></p>", "\\``</b>`"),
        ("<p>&#96;<code>&lt;!-- --&gt;</code></p>", "\\``<!-- -->`"),
        ("<p>&#96;<code>a &lt; b</code></p>", "``a < b`"),
    ],
)
def test_text_and_code_next_to_each_other_keep_their_delimiters(html: str, markdown: str) -> None:
    assert convert_html_to_markdown(html) == markdown
    assert all(token.type != "html_inline" for renderer in _RENDERERS for token in _inline(renderer, markdown))


_ITEM = '<img src="i">'


@pytest.mark.parametrize("tag", ["b", "strong", "i", "em"])
@pytest.mark.parametrize("cell", ["<td>{}</td>", "<th>{}</th>", "<td><p>{}</p></td>"])
@pytest.mark.parametrize("image", [f"<td>{_ITEM}</td>", ""])
@pytest.mark.parametrize("text", ["2*3*4 cm", "*Required* field", "*Terms apply", "notes*", "Price**", "a_b_c __d__", "_e_", "~~old~~ ~x~"])
def test_an_image_does_not_change_emphasis_in_a_table(text: str, image: str, cell: str, tag: str) -> None:
    row = cell.format(f"<{tag}>{text}</{tag}>")
    table = "<table><tr>{}</tr><tr><td>1</td></tr></table>"
    html = table.format(row + image) + (_ITEM if not image else "")
    markdown = convert_html_to_markdown(html)
    plain = html_to_markdown_adapter._markdown_content(html_to_markdown.convert(html, _CONVERTER_OPTIONS))

    assert markdown.split("\n")[0].split(" |")[0] == plain.split("\n")[0].split(" |")[0]
    if tag in ("b", "strong") and "*" in text:
        assert _strong_text(markdown) == _strong_text(plain)
        if "\\*" in plain:
            assert _strong_text(markdown) == [text]


def _strong_text(markdown: str) -> list[str]:
    """What the strong elements of a table show, for a reader of tables."""
    texts: list[str] = []
    for renderer in _RENDERERS[1:]:
        depth = 0
        for token in _inline(renderer, markdown):
            if token.type == "strong_open":
                depth += 1
                texts.append("")
            elif token.type == "strong_close":
                depth -= 1
            elif depth and token.type == "text":
                texts[-1] += token.content
    return texts


@pytest.mark.parametrize(
    ("html", "markdown"),
    [
        # The converter keeps bold next to bold apart only behind an asterisk it can see.
        ("<p>{}<b>Total*</b><b><em>net</em></b></p>", None),
        ("<p>{}<b>Total</b><b>*net</b></p>", None),
        ("<h2><b>Total*</b></h2><p>{}</p>", None),
        ("<ul><li><b>*Required*</b></li></ul><p>{}</p>", None),
        # Code in a label gets one backslash from the converter before a bracket, or none behind one of the sender.
        ('<p>{}<a href="l"><code>[x]:</code></a></p>', "![](i)[`[x]:`](l)"),
        ('<p>{}<a href="l"><code>\\[x]:</code></a></p>', "![](i)[`\\[x\\]:`](l)"),
        ('<p>{}<a href="l"><code>\\]</code></a></p>', "![](i)[`\\]`](l)"),
        ('<p>{}<a href="l"><code>\\[a-z</code></a></p>', "![](i)[`\\[a-z`](l)"),
        ('<p>{}<a href="l"><code>[a-z]\\]</code></a></p>', "![](i)[`[a-z]\\]`](l)"),
        ('<p>{}<a href="l"><code>\\\\]</code></a></p>', "![](i)[`\\\\\\]`](l)"),
        ('<p>{}<a href="l"><code>a\\</code></a></p>', "![](i)[`a\\`](l)"),
        ("<table><tr><td>{}<code>\\|</code></td></tr></table>", None),
        ("<p>{}<code>a\\*b</code></p>", "![](i)`a\\*b`"),
        # Code next to a backtick of the text is still written as code or as text, with every backslash.
        ("<p>{}<code>a\\*b</code>`<code>c`d</code></p>", "![](i)`a\\*b`\\```c`d``"),
        ("<p>{}<code>\\[x]</code>`<code>c`d</code></p>", "![](i)`\\[x]`\\```c`d``"),
    ],
)
def test_an_image_does_not_change_the_text_and_code_around_it(html: str, markdown: str | None) -> None:
    rendered = html.format(_ITEM)
    if markdown is None:
        raw = html_to_markdown_adapter._markdown_content(html_to_markdown.convert(rendered, _CONVERTER_OPTIONS))
        markdown = html_to_markdown_adapter._join_wrapped_header_lines(
            html_to_markdown_adapter._normalize_list_indentation(raw)
        )
    assert convert_html_to_markdown(rendered) == markdown


@pytest.mark.parametrize(
    ("html", "markdown"),
    [
        ("<p>Run https://t.example/a<code>npm i</code> now</p>", "Run https\\://t.example/a`npm i` now"),
        ("<p>Clone <b>https://git.example/</b><code>org/repo</code> now</p>", "Clone **https\\://git.example/**`org/repo` now"),
        ("<p>https://t.example/a![r]</p>", "https\\://t.example/a!\\[r\\]"),
        ("<p>www.t.example![r](u)</p>", "www\\.t.example!\\[r\\](u)"),
        # The second URL of a word would start where the first one no longer goes on.
        ('<p>www.a.example![x](u)https://c.example<a href="l">z</a></p>', "www\\.a.example!\\[x\\](u)https\\://c.example[z](l)"),
        # The brackets of a link that a URL runs into are no text of an image.
        (
            '<p>(https://shop.example/a)<a href="https://shop.example">[1]</a></p><p>[2]: ref</p>',
            "(https\\://shop.example/a)[\\[1\\]](https://shop.example)\n\n[2]: ref",
        ),
        # A link the converter writes as an autolink, an address and a finished URL stay as they are.
        ('<p>![x](u) <a href="https://b.example">https://b.example</a><code>k</code></p>', "!\\[x\\](u) <https://b.example>`k`"),
        ("<p>![x](u) a@b.example<code>k</code></p>", "!\\[x\\](u) a@b.example`k`"),
        ("<p>![x](u) https://b.example <code>k</code></p>", "!\\[x\\](u) https://b.example `k`"),
    ],
)
def test_a_bare_url_is_unlinked_before_what_it_must_not_take_in(html: str, markdown: str) -> None:
    assert convert_html_to_markdown(html) == markdown


@pytest.mark.parametrize(
    ("text", "markdown"),
    [
        ("Run https://t.example/a`npm i` now", "Run https\\://t.example/a`npm i` now"),
        ("https://t.example/a![r]", "https\\://t.example/a!\\[r\\]"),
        ("https://t.example/?a[]=1`![k](u)`", "https\\://t.example/?a\\[\\]=1`![k](u)`"),
        ("![x](u) https://t.example/a *b*", "!\\[x\\](u) https://t.example/a *b*"),
    ],
)
def test_a_bare_url_in_plain_text_is_unlinked_before_what_it_must_not_take_in(text: str, markdown: str) -> None:
    assert escape_plain_text(text) == markdown


@pytest.mark.parametrize(
    ("html", "markdown"),
    [
        # The alt text closes the bracket of the label, not the label.
        ('<p><a href="l">x[<img src="i" alt="]">y</a></p>', "[x\\[![\\]](i)y](l)"),
        # Alt text behind a code block that becomes text is literal too.
        ('<b><pre>[a]</pre> t <img src="i" alt="*x*"></b>', "**\\[a\\]**\n\n**t ![\\*x\\*](i)**"),
        # What stood behind a fence was code for a reader.
        ('<p><img src="i"><br>~~~ *a* `b`</p>', "![](i)  \n\\~\\~\\~ *a* \\`b\\`"),
        ("<b><pre>[a]<i>b</i></pre></b>", "**\\[a\\]b**"),
        ("<s>x!<pre>[a](u)</pre></s>", "~~x!\n\n\\[a\\](u)~~"),
        # A reader takes what is behind a fence in emphasis for code, where an escape would be shown.
        ("<b><pre>x = 1</pre></b><p>[a]&gt;</p>", "**x = 1**\n\n\\[a\\]>"),
        ('<p><img src="i"></p><b><pre>x = 1</pre></b><p>a*b</p>', "![](i)\n\n**\n```\nx = 1\n```\n**\n\na*b"),
        # A backslash before a "<" is shown.
        ("<p>![x](u)\\&lt;b</p>", "!\\[x\\](u)\\\\\\<b"),
        # Some readers want the brackets in a title in pairs around a linked image.
        ('<p><a href="l"><img src="i" alt="x" title="![r]"></a></p>', '[![x](i "!\\[r\\]")](l)'),
        ('<p><a href="l"><img src="i" alt="x" title="[a](u)"></a></p>', '[![x](i "\\[a\\](u)")](l)'),
    ],
)
def test_text_next_to_what_was_escaped_stays_text(html: str, markdown: str) -> None:
    assert convert_html_to_markdown(html) == markdown


def test_a_bracket_in_alt_text_does_not_close_the_label_of_its_link() -> None:
    markdown = convert_html_to_markdown('<p><a href="l">x[<img src="i" alt="]">y</a></p>')

    assert _links(markdown) == ["l"]
    assert _images(markdown) == ["i"]
    assert _visible(markdown) == "x[y"


_ORDINARY_WORDS = [
    "Total", "net", "a*b", "*", "**", "*Required*", "notes*", "_x_", "a_b", "__", ".~.", ".~~old~~.", "\\", "C:\\dir", "\\*", "5 * 3",
    "a@b.example", "(1)", "- x", "1. y", "# z", "&", "|", "caf\u00e9", ":",
]
_ORDINARY_URLS = ["https://t.example/a ", "www.t.example ", "http://t.example/a_b*c "]
_ORDINARY_CODE = ["npm i", "a*b", "\\*", "a\\", "x|y", "\\|", "~~", "_a_", "**", "C:\\dir", "&"]


def _random_ordinary_html(rng: random.Random) -> str:
    """HTML with images, tables, links and emphasis, and with no text that takes an escape."""

    def inline(depth: int = 0) -> str:
        parts: list[str] = []
        for _ in range(rng.randint(1, 4)):
            choice = rng.random()
            if choice < 0.5 or depth > 2:
                parts.append(escape(" ".join(rng.choice(words) for _ in range(rng.randint(1, 3)))))
            elif choice < 0.72:
                # One strike in another would start a "~~~~" fence.
                tag = rng.choice(["b", "strong", "i", "em", "u", "span", *(["s"] if depth == 0 else [])])
                parts.append(f"<{tag}>{inline(depth + 1)}</{tag}>")
            elif choice < 0.82:
                parts.append(f'<img src="i" alt="{rng.choice(["", "Logo", "a b", "2*3*4", "_x_"])}">')
            elif choice < 0.92 and "a" not in opened:
                opened.append("a")
                parts.append(f'<a href="https://l.example/x">{inline(depth + 1)}</a>')
                opened.pop()
            elif not opened and with_code:
                parts.append(f"<code>{escape(rng.choice(_ORDINARY_CODE))}</code>")
            if rng.random() < 0.3:
                parts.append(rng.choice([" ", "<br>"]))
        return "".join(parts)

    # A bare URL may take in the delimiter of code.
    with_code = rng.random() < 0.5
    words = [*_ORDINARY_WORDS, *([] if with_code else _ORDINARY_URLS)]
    opened: list[str] = []
    html: list[str] = []
    for _ in range(rng.randint(1, 3)):
        block = rng.choice(["p", "h2", "li", "td", "th", "blockquote"])
        if block in ("td", "th"):
            rows = "".join(f"<tr><{block}>{inline()}</{block}><{block}>{inline()}</{block}></tr>" for _ in range(2))
            html.append(f"<table>{rows}</table>")
        elif block == "li":
            html.append(f"<ul><li>{inline()}</li><li>{inline()}</li></ul>")
        else:
            html.append(f"<{block}>{inline()}</{block}>")
    return "".join(html)


@pytest.mark.parametrize("seed", range(10))
def test_random_ordinary_html_is_what_the_converter_writes(seed: int) -> None:
    rng = random.Random(seed)
    for _ in range(100):
        html = _random_ordinary_html(rng)
        content = html_to_markdown_adapter._markdown_content(html_to_markdown.convert(html, _CONVERTER_OPTIONS))
        expected = html_to_markdown_adapter._join_wrapped_header_lines(
            html_to_markdown_adapter._normalize_list_indentation(content)
        )
        assert convert_html_to_markdown(html) == expected, html


_MARKUP_TOKENS = {"link_open", "image", "em_open", "strong_open", "s_open", "html_inline", "code_inline"}


def _markup(markdown: str) -> list[str]:
    """What is live in the text; every renderer must agree on it."""
    seen = [
        sorted(token.type for token in _inline(renderer, markdown) if token.type in _MARKUP_TOKENS)
        for renderer in _RENDERERS
    ]
    assert set(seen[0]) == set(seen[1]) - {"s_open"}, markdown
    return seen[1]


def _lines(markdown: str) -> list[str]:
    """Rendered lines of paragraphs."""
    text = "".join(
        "\n" if token.type in ("softbreak", "hardbreak") else token.content for token in _inline(_RENDERERS[0], markdown)
    )
    return [" ".join(line.split()) for line in text.split("\n")]


_REAL_IMAGE_PARAGRAPH = '<p>a [b] <img src="i"></p>'


@pytest.mark.parametrize("before", ["", _REAL_IMAGE_PARAGRAPH])
@pytest.mark.parametrize("after", ["", "!", "[z]", "(u)", "`"])
@pytest.mark.parametrize("title", ["", "<img src=t>", "</a><b>", "[a](u)", "![a](u)", "a\\](u) `", "<n@example.com>"])
@pytest.mark.parametrize(
    "label",
    ["x]", "x[", "x](u)", "](u)", "[x](u)", "x][r]", "[r]", "[EXT] Read [more]", "x\\](u)", "[x\\](u)", "x] `", "<n@example.com>", "<b>", "x]:"],
)
def test_brackets_and_tags_in_a_link_keep_it_one_link(label: str, title: str, after: str, before: str) -> None:
    link = f'<a href="l" title="{escape(title)}">{escape(label)}</a>'
    markdown = convert_html_to_markdown(f"{before}<p>{link}{after}</p><p>[r]: v</p>")

    assert _links(markdown) == ["l"]
    assert _images(markdown) == ["i"] * bool(before)
    assert set(_markup(markdown)) <= {"link_open", "image"}
    opened = next(token for token in _inline(_RENDERERS[0], markdown) if token.type == "link_open")
    assert opened.attrs.get("title", "") == title
    assert _squash(label + after) in _visible(markdown)


@pytest.mark.parametrize(
    ("html", "markdown"),
    [
        ('<a href="l" title="&lt;img src=t&gt;">x]</a>!', '[x\\]](l "&lt;img src=t>")!'),
        (
            '<p>a [b] <img src="i"></p><p><a href="l" title="&lt;img src=t&gt;">x]</a></p>',
            'a [b] ![](i)\n\n[x\\]](l "&lt;img src=t>")',
        ),
        ('<p><img src="i"> <a href="l">[EXT] Read [more]</a></p>', "![](i) [[EXT] Read [more]](l)"),
        ('<p><img src="i"> <a href="l">x](https://t.example/u)</a></p>', "![](i) [x\\](https://t.example/u)](l)"),
        # Where a reader links the URL in the label, the title is text to it.
        (
            '<p><a href="l" title="[a](u) ![b](u) &lt;img src=t&gt;">see https://t.example</a></p>',
            '[see https://t.example](l "\\[a\\](u) !\\[b\\](u) &lt;img src=t>")',
        ),
        # Without a label the title is one.
        ('<p><a href="l" title="x](u) ![y](u) &lt;b&gt;"> </a></p>', '[x\\](u) !\\[y\\](u) \\<b>](l "x\\](u) !\\[y\\](u) &lt;b>")'),
    ],
)
def test_link_labels_and_titles_are_escaped_once(html: str, markdown: str) -> None:
    assert convert_html_to_markdown(html) == markdown


_MARKUP_TEXT = "[x](u) ![y](u) *a* __b__ ~~c~~ `d` <n@example.com> <b> &amp; \\* | a_b\n# h\n- i\n1. j\n> k\n===\n--"


@pytest.mark.parametrize(
    "around",
    [
        "<b>{}</b>", "<strong>{}</strong>", "<i>{}</i>", "<font>{}</font>", "<center>{}</center>", "<div><em>{}</em></div>", "<code>{}</code>", "<sup>{}</sup>",
        '<a href="l">{}</a>', "<ul><li>a<br>1. {}</li></ul>", "<ul><li><b>{}</b></li></ul>", "<blockquote><b>{}</b></blockquote>",
        "<p>a [b]</p><b>{}</b>",
    ],
)
def test_a_code_block_that_becomes_text_shows_its_characters(around: str) -> None:
    markdown = convert_html_to_markdown(around.replace("{}", f"<pre>{escape(_MARKUP_TEXT)}</pre>"))

    assert set(_markup(markdown)) <= {"strong_open", "em_open", "link_open"}
    assert len(_markup(markdown)) <= 1
    assert _links(markdown) == ["l"] * ("href" in around)
    for renderer in _RENDERERS:
        assert all(token.type != "heading_open" for token in renderer.parse(markdown)), markdown
    shown = _lines(markdown)
    wanted = _MARKUP_TEXT.split("\n")
    assert [line for line in wanted if not any(line in one for one in shown)] == [], markdown


def test_lines_of_a_code_block_that_becomes_text_stay_lines() -> None:
    assert convert_html_to_markdown("<b><pre>arr[0] = *p;\n# x</pre></b>") == "**arr\\[0\\] = \\*p;  \n\\# x**"
    assert convert_html_to_markdown("<b><pre>[x](https://t.example)</pre></b>") == "**\\[x\\](https://t.example)**"


def test_text_behind_a_code_block_in_emphasis_is_not_live() -> None:
    # Up to here a reader took all of it for code.
    markdown = convert_html_to_markdown(
        '<b><pre>[x](u)</pre></b><p>*a* [b](u) <a href="l">_c_</a> <a href="l" title="*d*"> </a></p>'
    )

    assert _links(markdown) == ["l", "l"]
    assert _markup(markdown) == ["link_open", "link_open", "strong_open"]
    assert _visible(markdown) == "[x](u)*a*[b](u)_c_*d*"


@pytest.mark.parametrize("wrap", ["<font><pre>{}</pre></font>", "<center><pre>{}</pre></center>"])
def test_a_body_of_one_pre_converts_as_its_plain_text(tmp_path: Path, wrap: str) -> None:
    text = "[x](https://t.example)\n# a\n  b *c* ![x](u) d"

    from_html = _convert(tmp_path, _message(wrap.replace("{}", text), "html"))

    assert from_html == _convert(tmp_path, _message(text, "plain"))
    assert _images(from_html) == []


# The renderers here do not link bare URLs, so these compare the exact output.
@pytest.mark.parametrize(
    ("html", "markdown"),
    [
        (
            "https://example.com<code>foo *x* &lt;n@example.com&gt;</code>",
            "https\\://example.com`foo *x* <n@example.com>`",
        ),
        ("<p>https://t.example/<code>a &amp;amp; ~~b~~ __c__ d_e | `f`</code></p>", "https\\://t.example/`` a &amp; ~~b~~ __c__ d_e | `f` ``"),
        (
            "https://example.com<code>a_b_ ~~c~~ __d__ https://z.example &amp;amp;</code>",
            "https\\://example.com`a_b_ ~~c~~ __d__ https://z.example &amp;`",
        ),
        ("<p>https://t.example/a<code>b_ c</code></p>", "https\\://t.example/a`b_ c`"),
        ("<p>www.t.example<code>~~a~~</code></p>", "www\\.t.example`~~a~~`"),
        # A bare URL directly before a real link is unlinked; white space ends it.
        ('<p>![a](https://t.example/a)<a href="l">b</a></p>', "!\\[a\\](https\\://t.example/a)[b](l)"),
        ('<p>https://t.example/a<a href="l">b</a></p>', "https\\://t.example/a[b](l)"),
        ('<p>https://t.example/a <a href="l">b</a></p>', "https://t.example/a [b](l)"),
    ],
)
def test_code_behind_a_bare_url_stays_code_and_image_text_is_literal(html: str, markdown: str) -> None:
    assert convert_html_to_markdown(html) == markdown
    assert set(_markup(markdown)) <= {"link_open", "code_inline"}
    assert _markup(markdown).count("code_inline") == html.count("<code>")


@pytest.mark.parametrize(
    ("html", "visible"),
    [
        ('<p>&#96;*a* [b](u) ![x](u) &lt;n@example.com&gt;&#96; _c_</p>', "`*a*[b](u)![x](u)<n@example.com>`_c_"),
        ('<p>![a *b* `c`](u "*d* [e](f) &lt;n@example.com&gt;") *g*</p>', '![a*b*`c`](u"*d*[e](f)<n@example.com>")*g*'),
        ("<p>*a ![*b*](u) c* d*</p>", "*a![*b*](u)c*d*"),
    ],
)
def test_escapes_do_not_bring_the_text_of_a_construct_to_life(html: str, visible: str) -> None:
    markdown = convert_html_to_markdown(html)

    assert _markup(markdown) == []
    assert _visible(markdown) == visible


def test_a_backslash_at_the_end_of_alt_text_does_not_reach_the_text_behind_it() -> None:
    assert convert_html_to_markdown('<p><img src="i" alt="a\\">*b*</p>') == "![a\\\\](i)*b*"
    assert _visible(convert_html_to_markdown('<h2><img src="i" alt="a\\">*b*</h2>')) == "a\\b"


def test_plain_image_text_has_no_markup_inside() -> None:
    text = '![a *b* ~c~](u "*d* [e](f) <n@example.com>") *g* [h](i)'
    markdown = escape_plain_text(text)

    # What is not part of the image text stays as written.
    assert markdown == '!\\[a \\*b\\* \\~c\\~\\](u "\\*d\\* \\[e\\](f) <n\\@example.com>") *g* [h](i)'
    assert _markup(markdown.replace("<", "&lt;")) == ["em_open", "link_open"]


@pytest.mark.parametrize(
    ("html", "markdown"),
    [
        ('<p>A</p><pre><img src="q" alt="(cid">:logo)</pre>', "A\n\n```\n(cid:logo)\n```"),
        ('<p><img src="q" alt="(cid">:logo)</p>', "![(cid](q):logo)"),
        ('<h2><img src="q" alt="(cid">:logo)</h2>', "## (cid:logo)"),
    ],
)
def test_a_reference_in_alt_text_and_text_stays_as_written(tmp_path: Path, html: str, markdown: str) -> None:
    assert _convert(tmp_path, _message(html, "html", logo=True), embed_inline_images=True) == markdown


@pytest.mark.parametrize(
    "wrap",
    [
        "<p>{}</p>", "<h2>{}</h2>", "<p>a</p><pre>{}</pre>", "<p>a</p><b><pre>[{}</pre></b>", "<p>a <code>{}</code></p>",
        "<p>https://t.example/<code>{}</code></p>", '<p><a href="l">{}</a></p>', '<div><a href="l">{}<div>z</div></a></div>',
    ],
)
@pytest.mark.parametrize("cut", [1, 4, 5, 9])
def test_a_reference_put_together_from_alt_text_is_not_embedded(tmp_path: Path, wrap: str, cut: int) -> None:
    text = "(cid:logo)"
    html = wrap.replace("{}", f'<img src="q" alt="{text[:cut]}">{text[cut:]}') + '<p><img src="cid:logo" alt="z"></p>'

    body = _convert(tmp_path, _message(html, "html", logo=True), embed_inline_images=True)

    assert body.count("data:") == 1
    assert f"![z]({_DATA_URI})" in body
    if "q" not in _images(body):
        assert text in _squash(body)
    bundle = convert_to_bundle(
        tmp_path / "m.eml", bundle_root=tmp_path / f"{cut}", source_handling="copy",
        options=ConvertOptions(strip_signature_images=False),
    )
    assert bundle.markdown is not None
    assert _body(bundle.markdown).count("logo") == body.count("logo") + 1


_THREE_LINKS = '<a href="u">q</a>' * 3


@pytest.mark.parametrize(
    "html",
    [
        "<p>&#96;<span>&#96;&#96;</span></p><pre>{}</pre>",
        "<p>~<span>~~</span></p><pre>~~~\n{}</pre>",
        "<ol><li><br>a</li><li><pre>{}</pre></li></ol>",
        "<ol><li></li><li><pre>{}</pre></li></ol>",
        # The converter writes a table with this many links as a list.
        f"<table><tr><td><pre>a\n{{}}\n\n&#96;&#96;&#96;b</pre>{_THREE_LINKS}</td></tr></table>",
        f"<blockquote><table><tr><td><pre>a\n{{}}</pre>{_THREE_LINKS}</td></tr></table></blockquote>",
        f"<table><tr><td><b><pre>a\n{{}}</pre></b>{_THREE_LINKS}</td></tr></table>",
        f"<table><tr><td><pre>a\n{{}}</pre></td><td><pre>{{}}</pre>{_THREE_LINKS}</td></tr></table>",
    ],
)
def test_code_blocks_stay_code_behind_text_and_in_lists(html: str) -> None:
    markdown = convert_html_to_markdown(html.replace("{}", f"![x]({URL})"))

    assert _images(markdown) == []
    assert _visible(markdown).count(f"![x]({URL})") == html.count("{}")
    # The text is code there, so it holds no escapes.
    assert "\\[" not in markdown


@pytest.mark.parametrize("block", ["<div>z</div>", "<pre>z</pre>", "<ul><li>z</li></ul>", "<h2>z</h2>"])
@pytest.mark.parametrize(
    ("alt", "after"),
    [("!", f"[x]({URL})"), ("![", f"x]({URL})"), ("`", f"<code>![x]({URL})</code>"), ("\\", f"<code>![x]({URL})</code>")],
)
def test_alt_text_written_without_its_image_is_text(alt: str, after: str, block: str) -> None:
    # The converter writes no image in a link around a block, only the alt text.
    markdown = convert_html_to_markdown(f'<div><a href="u"><b><img src="i" alt="{alt}">{after}</b>{block}</a></div>')

    assert _images(markdown) == []
    assert URL not in _links(markdown)


@pytest.mark.parametrize("marker", ["1. ", "2) ", "* ", "+ ", "<span>12. </span>", "1.\n", "b\n1. "])
def test_a_code_block_behind_a_list_marker_in_the_text_of_an_item_is_not_live(marker: str) -> None:
    tag = '&lt;<b></b>img src="u"&gt;'
    markdown = convert_html_to_markdown(f"<ul><li>a<br>{marker}<pre>x\n![x]({URL})\n{tag}</pre></li></ul>")

    assert _images(markdown) == []
    assert f"![x]({URL})" in _visible(markdown)
    assert all(token.type != "html_inline" for renderer in _RENDERERS for token in _inline(renderer, markdown))


def test_text_the_converter_fails_on_once_marked_is_kept_as_text(monkeypatch) -> None:
    # html-to-markdown 4.2.1 fixed the UTF-8 boundary panic on marked <sup>/<sub>;
    # verify the input converts safely without panicking and also test the panic fallback path.
    clean_warnings: list[dict[str, str]] = []
    clean_markdown = convert_html_to_markdown(f"<div><li><sup>&gt![x]({URL}) [</sup>-", warnings=clean_warnings)
    assert clean_warnings == []
    assert _images(clean_markdown) == _links(clean_markdown) == []
    assert f"![x]({URL})" in _visible(clean_markdown)

    def _raise_panic(*_args, **_kwargs):
        raise html_to_markdown_adapter._CONVERTER_PANIC("simulated panic on marked text")

    monkeypatch.setattr(html_to_markdown_adapter, "convert", _raise_panic)
    warnings: list[dict[str, str]] = []
    markdown = convert_html_to_markdown(f"<div><li><sup>&gt![x]({URL}) [</sup>-", warnings=warnings)

    assert [warning["code"] for warning in warnings] == ["html_content_skipped"]
    assert _images(markdown) == _links(markdown) == []
    assert f"![x]({URL})" in _visible(markdown)


_DEFINITION = f"\n\n[r]: {URL}\n"


@pytest.mark.parametrize("spelling", ["![outer ![inner](u)][r]", "![a [b](u) ![c]][r]", "![x][r]", "![r][]", "![r]", "![x [r]][r]", "!\\[r]", "\\![r]"])
@pytest.mark.parametrize("kind", ["html", "plain"])
def test_reference_images_spelled_in_text_are_shown_literally(kind: str, spelling: str) -> None:
    if kind == "html":
        markdown = convert_html_to_markdown(f"<p>{spelling}</p><p>[r]: {URL}</p>")
    else:
        markdown = escape_plain_text(spelling + _DEFINITION)

    assert _images(markdown) == []
    assert _links(markdown) == []
    assert _visible(markdown) == _squash(spelling)


@pytest.mark.parametrize(
    ("html", "text"),
    [
        (f'<p>Hello!<a href="{URL}">x</a></p>', "Hello!x"),
        (f'<p>Hello!<span><a href="{URL}">x</a></span></p>', "Hello!x"),
        (f'<p><span>Hello!</span><a href="{URL}"><b>x</b></a></p>', "Hello!x"),
        (f'<p>Hello\\!<a href="{URL}">x</a></p>', "Hello\\!x"),
        (f'<p>Hello!\\<a href="{URL}">x</a></p>', "Hello!\\x"),
        (f'<h2>Hello!<a href="{URL}">x</a></h2>', "Hello!x"),
        (f'<div>Hello!<table><tr><td><code> </code></td></tr></table><a href="{URL}">x</a></div>', "Hello!x"),
        (f'<p>Hello!\n<a href="{URL}">x</a></p>', "Hello!x"),
        (f'<div>Hello!</div><a href="{URL}">x</a>', "Hello!x"),
        (f'<td>Hello!</td><td><a href="{URL}">x</a></td>', "Hello!x"),
        (f'<p>`Hello!<a href="{URL}">x</a>`</p>', "`Hello!x`"),
        (f'<p><a href="{URL}">![x](https://b.example)</a></p>', "![x](https://b.example)"),
    ],
)
def test_exclamation_mark_before_a_real_link_keeps_the_link(html: str, text: str) -> None:
    markdown = convert_html_to_markdown(html)

    assert _images(markdown) == []
    assert _links(markdown) == [URL]
    assert _visible(markdown) == text


def test_exclamation_mark_before_a_link_is_escaped_once() -> None:
    assert convert_html_to_markdown('<p>Hello!<a href="https://b.example">x</a></p>') == "Hello\\![x](https://b.example)"
    assert convert_html_to_markdown("<p>Hello! [a] b `c`</p>") == "Hello! [a] b `c`"
    assert convert_html_to_markdown('<p>Hi!</p><p><a href="https://b.example">x</a></p>') == "Hi!\n\n[x](https://b.example)"


@pytest.mark.parametrize(
    "html",
    [
        "<p>a!{}</p>",
        "<p>\\{}</p>",
        "<p>`{}`</p>",
        "<p>[x]({})</p>",
        "<p>[x](u \"{}\")</p>",
        "<p>[r]: {}</p>",
        "<p>[{}](u)</p>",
        '<p><a href="https://b.example">{}</a></p>',
        '<p>!<a href="https://b.example">{}</a></p>',
        "<p>![x{}](u)</p>",
        "<p>![x]{}(u)</p>",
        "<p>` {} <code>z</code></p>",
    ],
)
@pytest.mark.parametrize("alt", ["", "a`b", "a]b", "![x](u)\\`", "\\[!\\![x]](u)", "a\n1. b", "![x](u)", "a\nb"])
def test_a_real_image_stays_an_image_whatever_text_is_around_it(html: str, alt: str) -> None:
    image = f'<img src="{URL}" alt="{escape(alt)}">'

    assert _images(convert_html_to_markdown(html.replace("{}", image))) == [URL]


def test_alt_text_cut_by_a_table_cannot_spell_an_image() -> None:
    html = f'<p><img src="u" alt="a|![x]({URL})(">|b<br>--|--|--</p>'

    markdown = convert_html_to_markdown(html)

    # The table takes the real image apart in one of the renderers.
    for renderer in _RENDERERS:
        assert all(token.attrs["src"] == "u" for token in _inline(renderer, markdown) if token.type == "image")


@pytest.mark.parametrize("title", [f"![x]({URL})", f"a&#10;&#10;![x]({URL})", f"a&#10;# ![x]({URL})", f"a&#13;&#13;![x]({URL})", "a`b"])
@pytest.mark.parametrize("element", ['<img src="u" title="{}">', '<a href="u" title="{}">[z](y)</a>', '<a href="u" title="{}">[r]</a>'])
def test_titles_cannot_spell_an_image(title: str, element: str) -> None:
    html = f"<p>{element.replace('{}', title)} <code>![x]({URL})</code></p><p>[r]: y</p>"

    assert URL not in _images(convert_html_to_markdown(html))


def test_no_free_sentinel_falls_back_to_text_without_images(monkeypatch) -> None:
    monkeypatch.setattr(html_to_markdown_adapter, "_LESS_THAN_SENTINEL_RANGES", ((0xE000, 0xE003),))
    warnings: list[dict[str, str]] = []

    markdown = convert_html_to_markdown(
        f'<p>\ue000 ![x]({URL}) &lt;b&gt; Hi!<a href="{URL}">y</a></p>', warnings=warnings
    )

    assert _images(markdown) == []
    assert _visible(markdown) == _squash(f"\ue000![x]({URL})<b>Hi!y")
    assert [warning["code"] for warning in warnings] == ["html_content_skipped"]


def test_text_fallback_shows_image_text_literally(monkeypatch) -> None:
    monkeypatch.setattr(html_to_markdown_adapter, "convert", lambda *_args, **_kwargs: {
        "content": "LOSSY", "warnings": [{"kind": "depth_limit_exceeded"}],
    })
    html = f'<p>\\!<b>[x]({URL})</b> &lt;b&gt; `q</p><img src="u" alt="![x]({URL})"><pre>![r]</pre><p>[r]: {URL}</p>'

    markdown = convert_html_to_markdown(html)

    assert _images(markdown) == []
    assert _visible(markdown) == _squash(f"\\![x]({URL})<b>`q![x]({URL})![r]")


@pytest.mark.parametrize(
    ("text", "visible"),
    [
        (f"![x]({URL})", f"![x]({URL})"),
        (f"\\![x]({URL})", f"\\![x]({URL})"),
        (f"\\\\![x]({URL})", f"\\\\![x]({URL})"),
        (f"!\\[x]({URL})", f"!\\[x]({URL})"),
        (f"[![x]({URL})](https://b.example)", None),
        (f"![a\nb]({URL})", f"![ab]({URL})"),
        (f"- ![x]({URL})", f"![x]({URL})"),
        (f"# ![x]({URL})", f"#![x]({URL})"),
        (f"![x](<{URL}>)", f"![x](<{URL}>)"),
        (f"a ` b\n`![x]({URL})`", None),
        (f"[a](`) b` `![x]({URL})`", None),
        (f"[a](\n`a) `![x]({URL})`", None),
        (f"a | b\n--|--\n`c|![x]({URL})`", None),
        (f"a | b\n--|--\n`c|d` `![x]({URL})`", None),
        (f"\\`![x]({URL})`", f"`![x]({URL})`"),
        (f"- ```\n![x]({URL})", None),
    ],
)
def test_plain_text_that_spells_an_image_is_shown_literally(tmp_path: Path, text: str, visible: str | None) -> None:
    markdown = _convert(tmp_path, _message(text, "plain"))

    assert _images(markdown) == []
    assert URL not in _links(markdown)
    if visible is not None:
        assert _visible(markdown) == _squash(visible)


@pytest.mark.parametrize(
    "text",
    [
        f"see `![x]({URL})` here",
        f"see ``a`![x]({URL})`` here",
        f"`a`\n`![x]({URL})`",
        f"a ` b\n\n`![x]({URL})`",
        f"```\n![x]({URL})\n```",
        f"a ` b\n```\n![x]({URL})\n```\n`![x]({URL})`",
    ],
)
def test_image_text_in_plain_text_code_stays_as_written(text: str) -> None:
    assert escape_plain_text(text) == text
    assert _images(text) == []


@pytest.mark.parametrize("options", [{}, {"strip_tracking_pixels": True, "strip_signature_images": True}])
@pytest.mark.parametrize("mode", ["latest", "structured"])
def test_image_text_is_escaped_once_in_every_zone(tmp_path: Path, mode: str, options: dict[str, bool]) -> None:
    text = (
        f"Top ![a]({URL})\n\n> quoted ![b]({URL})\n\nInline answer\n\n"
        "---------- Forwarded message ---------\n"
        f"From: Bob ![c]({URL}) <bob@example.com>\nDate: Mon, Mar 2, 2026 at 9:00 AM ![d]({URL})\n"
        f"Subject: Plan ![e]({URL})\nTo: a@example.com\n\nForwarded ![f]({URL})\n\n"
        f"On Mon, Mar 2, 2026 at 9:00 AM Al ![g]({URL}) <al@example.com> wrote:\n> old ![h]({URL})\n"
    )
    html = "".join(f"<p>{escape(line)}</p>" for line in text.splitlines() if line)
    for subtype, content in (("plain", text), ("html", html)):
        body = _convert(tmp_path, _message(content, subtype), thread_mode=mode, **options)

        assert _images(body) == []
        assert URL not in _links(body)
        assert body.count(f"\\]({URL})") == 8, body
        visible = _visible(body)
        for letter in "abcdefgh":
            assert f"![{letter}]({URL})" in visible


def test_attached_message_text_and_heading_never_become_images(tmp_path: Path) -> None:
    inner = _message(f"Inner ![x]({URL})", "plain")
    inner.replace_header("Subject", f"![s]({URL}) \\![t]({URL})")
    inner["Date"] = "Mon, 02 Mar 2026 09:00:00 +0000"
    outer = _message("Outer", "plain")
    outer.add_attachment(inner)

    body = _convert(tmp_path, outer)

    assert _images(body) == []
    assert f"![s]({URL})\\![t]({URL})Inner![x]({URL})" in _visible(body)


def test_headings_escape_image_text_across_fields() -> None:
    heading = attached_message_header("a ` b", f"![d]({URL})", f"`![s]({URL})` ![r]")

    assert _images(heading + _DEFINITION) == []


def test_heading_value_cut_out_of_a_code_span_stays_text(tmp_path: Path) -> None:
    html = (
        "<p>Reply</p><blockquote><p>"
        f"Le 5 mars 2026, <code>x, ![y]({URL}) a écrit :</code></p><p>old</p></blockquote>"
    )

    body = _convert(tmp_path, _message(html, "html"), thread_mode="structured")

    assert _images(body) == []


def test_pre_only_html_body_is_escaped_as_plain_text(tmp_path: Path) -> None:
    body = _convert(tmp_path, _message(f"<pre>Hi ![x]({URL})</pre>", "html"))

    assert body == f"Hi !\\[x\\]({URL})"


def test_html_repair_path_escapes_image_text(tmp_path: Path, monkeypatch) -> None:
    real = pipeline_mod.html_to_markdown

    def failing(html: str, **kwargs: object):
        if "<i>" in html:
            raise RuntimeError("boom")
        return real(html, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(pipeline_mod, "html_to_markdown", failing)
    message = _message(f'<p>!<i>[x]({URL})</i> ![t](cid:logo) <img src="cid:logo" alt="q"></p>', "html", logo=True)

    body = _convert(tmp_path, message, allow_html_repair_on_panic=True, embed_inline_images=True)

    assert _images(body) == [_DATA_URI]
    assert _visible(body) == f"![x]({URL})![t](cid:logo)"


_CID_HTML = (
    '<p><img src="cid:logo" alt="q"> ![t](cid:logo) (cid:logo) [l](CID:logo) (ci<b></b>d:logo)</p>'
    '<p><code>![c](cid:logo)</code></p><pre>![p](cid:logo)</pre>'
    '<p>Hi!<a href="cid:logo">link</a></p>'
)


def test_only_real_elements_are_embedded(tmp_path: Path) -> None:
    body = _convert(tmp_path, _message(_CID_HTML, "html", logo=True), embed_inline_images=True)

    assert _images(body) == [_DATA_URI]
    assert body.count(_DATA_URI) == 2
    assert f"Hi\\![link]({_DATA_URI})" in body
    for literal in ("!\\[t\\](cid:logo) (cid:logo) [l](CID:logo) (cid:logo)", "`![c](cid:logo)`", "\n![p](cid:logo)\n"):
        assert literal in body


def test_literal_references_in_plain_text_are_never_embedded(tmp_path: Path) -> None:
    text = "![t](cid:logo) (cid:logo) `![t](cid:logo)`"
    for content, subtype in ((text, "plain"), (f"<pre>{text}</pre>", "html")):
        body = _convert(tmp_path, _message(content, subtype, logo=True), embed_inline_images=True)

        assert body == "!\\[t\\](cid:logo) (cid:logo) `![t](cid:logo)`"


def test_embedding_keeps_raw_html_as_it_was(tmp_path: Path) -> None:
    source = tmp_path / "m.eml"
    source.write_bytes(_message(_CID_HTML, "html", logo=True).as_bytes())
    outputs = []
    for embed in (False, True):
        options = ConvertOptions(include_raw_html=True, embed_inline_images=embed, strip_signature_images=False)
        result = convert(source, output=tmp_path / f"{embed}.md", options=options)
        assert result.output is not None
        outputs.append(result.output.read_text(encoding="utf-8").split("\n---\n", 1)[0])

    assert outputs[0] == outputs[1]


@pytest.mark.parametrize("scheme", ["c\u0131d", "c\u0130d", "\uff43id"])
def test_only_an_ascii_scheme_names_an_inline_part(tmp_path: Path, scheme: str) -> None:
    text = f"({scheme}:logo) `({scheme}:logo)`"
    html = f'<p>({scheme}:logo) <a href="{scheme}:logo">l</a> <code>({scheme}:logo)</code></p><pre>({scheme}:logo)</pre>'
    for content, subtype in ((text, "plain"), (f"<pre>{text}</pre>", "html"), (html, "html")):
        body = _convert(tmp_path, _message(content, subtype, logo=True), embed_inline_images=True)

        assert "data:" not in body
        assert f"({scheme}:logo)" in body


def test_every_ascii_case_of_the_scheme_is_embedded(tmp_path: Path) -> None:
    html = '<p><img src="CiD:logo"> (CiD:logo)</p>'

    body = _convert(tmp_path, _message(html, "html", logo=True), embed_inline_images=True)

    assert body == f"![]({_DATA_URI}) (CiD:logo)"


def test_bundle_keeps_literal_references(tmp_path: Path) -> None:
    source = tmp_path / "m.eml"
    source.write_bytes(_message(_CID_HTML, "html", logo=True).as_bytes())

    bundle = convert_to_bundle(
        source, bundle_root=tmp_path / "out", source_handling="copy",
        options=ConvertOptions(strip_signature_images=False),
    )

    assert bundle.markdown is not None
    body = _body(bundle.markdown)
    assert _images(body) == ["cid:logo"]
    assert "!\\[t\\](cid:logo) (cid:logo)" in body


@pytest.mark.parametrize("subtype", ["plain", "html"])
def test_later_passes_recognize_text_with_escaped_images(tmp_path: Path, subtype: str) -> None:
    image = f"![x]({URL})"
    text = (
        f"See attached {image}\n\nBody!\n\n-- \nSignature {image}\n\n"
        f"On Mon, Mar 2, 2026 at 9:00 AM Al {image} <al@example.com> wrote:\n> old {image}\n"
    )
    content = text if subtype == "plain" else "".join(f"{escape(line)}<br>" for line in text.splitlines())
    source = tmp_path / "m.eml"
    source.write_bytes(_message(content, subtype).as_bytes())
    options = ConvertOptions(strip_signatures=True, thread_mode="structured")

    result, _parsed, rendered, diagnostics, _threaded = pipeline_mod._build_pipeline_snapshot(source, options)

    assert result.success
    assert "Signature" not in rendered.body
    assert f"## From Al !\\[x\\]({URL}) " in rendered.body
    assert diagnostics is not None
    assert [warning["code"] for warning in diagnostics["warnings"]] == ["attachment_reference_without_attachments"]
    assert _images(rendered.body) == []


_TEXT_ATOMS = [
    "!", "!", "[", "[", "]", "]", "(", ")", "\\", "`", "``", "<", "a", "b", " ", "![x](u)", "](u)", "[r]", "!["
]
_REAL_IMAGE = '<img src="i" alt="q">'
_TAGS_AND_URLS = [
    '<img src="t">', "<img src='t'>", "<img src=t>", "</b>", "<!--", "https://t.example/a", "HTTP://t.example",
    "ftp://t.example/(", "www.t.example", "a@t.example",
]
_ALTS = ["x\\", "\\", "!", "a`", "[", "x]", "![x](u)", '<img src="t">', "www.t.example", "a|\\"]
_ESCAPE_OR_CODE_RE = re.compile(r"\\.|(`++)(?P<code>.+?)(?<!`)\1(?!`)", re.DOTALL)
_LINK_RE = re.compile(r'\]\([^\s()]*(?: "(?:\\.|[^"\\])*+")?\)')
_URL_BEFORE_MARKUP_RE = re.compile(r"(?:(?:https?|ftp)://|www\.)[^\s<\0]*(?:\0|\\<(?:img|/b|!--))", re.IGNORECASE)


def _random_html(rng: random.Random) -> tuple[str, str, int, int]:
    """HTML with its visible text and its numbers of images and links."""
    html: list[str] = []
    text: list[str] = []
    images = links = 0
    for _ in range(rng.randint(1, 3)):
        html.append("<p>")
        opened: list[str] = []
        for _ in range(rng.randint(1, 12)):
            choice = rng.random()
            if choice < 0.62:
                atom = rng.choice(_TEXT_ATOMS)
                html.append(escape(atom))
                text.append(atom)
            elif choice < 0.70:
                html.append(rng.choice(["<br>", "\n"]))
            elif choice < 0.77:
                html.append(_REAL_IMAGE)
                images += 1
            elif choice < 0.84:
                label = rng.choice(["z", "z!", "[z]", "<b>z</b>"])
                html.append(f'<a href="l">{label}</a>')
                text.append(re.sub("<.*?>", "", label))
                links += 1
            elif choice < 0.90:
                code = "".join(rng.choice(_TEXT_ATOMS) for _ in range(3)).strip() or "c"
                html.append(f"<code>{escape(code)}</code>")
                text.append(code)
            elif opened:
                html.append(f"</{opened.pop()}>")
            else:
                opened.append(rng.choice(["b", "span", "i", "sup"]))
                html.append(f"<{opened[-1]}>")
        html += (f"</{tag}>" for tag in reversed(opened))
        html.append("</p>")
    return "".join(html), "".join(text), images, links


@pytest.mark.parametrize("seed", range(20))
def test_random_html_shows_its_images_and_its_text(seed: int) -> None:
    rng = random.Random(seed)
    for _ in range(40):
        html, text, images, links = _random_html(rng)
        markdown = convert_html_to_markdown(html)

        assert _images(markdown) == ["i"] * images, (html, markdown)
        # A link or code span spelled in text stays live and hides its markup;
        # a lone backslash before punctuation is not shown either. Emphasis next
        # to punctuation and backticks next to code can show their delimiters.
        codes = sum(token.type == "code_inline" for token in _inline(_RENDERERS[0], markdown))
        if len(_links(markdown)) == links and codes <= html.count("<code>"):
            hidden = str.maketrans("", "", "\\`*")
            assert _visible(markdown).translate(hidden) == _squash(text).translate(hidden), (html, markdown)


def _live_code_as_nul(part: re.Match[str]) -> str:
    code = part["code"]
    if code is None:
        return part[0]
    return "\0" if re.search(r"!\[|<(?:img|/b|!--)", code) else " "


def _random_mixed_html(rng: random.Random) -> tuple[str, int]:
    """HTML of text, code, spelled tags, URLs and elements that convert to nothing, with its number of images."""
    html: list[str] = []
    images = 0

    def text(count: int) -> str:
        return "".join(rng.choice(_TEXT_ATOMS if rng.random() < 0.6 else _TAGS_AND_URLS) for _ in range(count))

    for _ in range(rng.randint(1, 4)):
        block = rng.choice(["p", "p", "h2", "h4", "blockquote", "li", "td", "pre", "b><pre"])
        opened: list[str] = []
        # Without a "[" or tag that block stays a fence, which other text can go on in.
        html.append({"li": "<ol><li>", "td": "<table><tr><td>", "b><pre": "<b><pre>["}.get(block, f"<{block}>"))
        for _ in range(rng.randint(1, 10)):
            choice = rng.random()
            if block == "b><pre":
                html.append(escape(text(2)))
            elif choice < 0.45:
                html.append(escape(text(1)))
            elif choice < 0.62:
                code = escape(text(rng.randint(1, 3)))
                html.append(f"<code>{code}</code>" if block != "pre" else code)
            elif choice < 0.74:
                html.append(rng.choice(_EMPTY_ELEMENTS))
            elif choice < 0.84:
                html.append(f'<img src="i" alt="{escape(rng.choice(_ALTS))}">')
                images += block not in ("h2", "h4", "pre")
            elif choice < 0.89:
                title = f' title="{escape(text(2))}"' if rng.random() < 0.5 else ""
                html.append(f'<a href="l"{title}>{escape(text(1))}</a>')
            elif choice < 0.92:
                html.append("<br>")
            elif opened:
                html.append(f"</{opened.pop()}>")
            else:
                opened.append(rng.choice(["b", "span", "i"]))
                html.append(f"<{opened[-1]}>")
        html += (f"</{tag}>" for tag in reversed(opened))
        html.append({"li": "</li></ol>", "td": "</td></tr></table>", "b><pre": "</pre></b>"}.get(block, f"</{block}>"))
    return "".join(html), images


@pytest.mark.parametrize("seed", range(20))
def test_random_html_with_tags_and_urls_shows_only_its_images(seed: int) -> None:
    rng = random.Random(seed)
    for _ in range(60):
        html, images = _random_mixed_html(rng)
        markdown = convert_html_to_markdown(html)

        # A table may cut a real image open; what it leaves must not be new.
        assert set(shown := _images(markdown)) <= {"i"} and len(shown) <= images, (html, markdown)
        if "<td>" not in html:
            assert len(shown) == images, (html, markdown)
        for renderer in _RENDERERS:
            assert all(not token.type.startswith("html") for token in renderer.parse(markdown)), (html, markdown)
            assert all(token.type != "html_inline" for token in _inline(renderer, markdown)), (html, markdown)
        # Nothing here links bare URLs, so look for what one would take in.
        for token in _RENDERERS[0].parse(markdown):
            if token.type == "inline":
                source = _ESCAPE_OR_CODE_RE.sub(_live_code_as_nul, token.content)
                source = _LINK_RE.sub(" ", source)
                assert _URL_BEFORE_MARKUP_RE.search(source) is None, (html, markdown)


_LITERAL_ATOMS = [
    *_TEXT_ATOMS, *_TAGS_AND_URLS, "*", "*", "**", "_", "__", "~~", "*a*", "_a_ ", "<n@example.com>", "&amp;", "|", "[x](u)", "](u \"",
    '"', "\n", "\n# ", "\n- ", "\n1. ", "\n> ", "\n===", "x",
]


@pytest.mark.parametrize("seed", range(20))
def test_random_labels_titles_and_former_code_hold_no_markup(seed: int) -> None:
    rng = random.Random(seed)

    def text(most: int = 6) -> str:
        return "".join(rng.choice(_LITERAL_ATOMS) for _ in range(rng.randint(1, most))) + "z"

    for _ in range(60):
        html: list[str] = []
        shown: list[str] = []
        links: list[tuple[str, str]] = []
        allowed = {"link_open"}
        for number in range(rng.randint(1, 3)):
            choice = rng.random()
            if choice < 0.35:
                # Emphasis in a label is as in any other text, and so is a backslash before a lone "<".
                label = re.sub(r"[*_~`]|\\(?=[*_~`]*<\s)", "", text())
                title = text().replace("&", "") if rng.random() < 0.7 else ""
                code = ""
                if rng.random() < 0.4:
                    # The converter puts a backslash before a bracket of code in a label.
                    code = re.sub(r"[][\s]", "", text()) or "z"
                    allowed.add("code_inline")
                inner = escape(label) + (f" <code>{escape(code)}</code>" if code else "")
                html.append(f'<p>w <a href="l{number}" title="{escape(title)}">{inner}</a>!</p>')
                shown.append(f"w {label}{code}!")
                links.append((f"l{number}", title))
            elif choice < 0.5:
                title = re.sub(r"[*_~`&]|\\(?=[*_~`]*<\s)", "", text())
                html.append(f'<p>w <a href="l{number}" title="{escape(title)}"> </a></p>')
                shown.append(f"w {title}")
                links.append((f"l{number}", title))
            elif choice < 0.75:
                # The delimiters of an element are shown where a blank line cuts it.
                code = re.sub(r"\n\s*(?=\n)", "", text(3) + "![" + text(10) if rng.random() < 0.5 else "![" + text(10))
                code = code.lstrip()
                html.append(f"<b><pre>{escape(code)}</pre></b>")
                shown.append(code)
                allowed.add("strong_open")
            else:
                code = text()
                html.append(f"<p>https://t.example/<code>{escape(code)}</code></p>")
                shown.append(f"https://t.example/{code}")
                allowed.add("code_inline")
        markdown = convert_html_to_markdown("".join(html))

        assert set(_markup(markdown)) <= allowed, (html, markdown)
        opened = [token for token in _inline(_RENDERERS[0], markdown) if token.type == "link_open"]
        found = [(token.attrs["href"], " ".join(str(token.attrs.get("title", "")).split())) for token in opened]
        assert found == [(href, " ".join(title.split())) for href, title in links], (html, markdown)
        assert _visible(markdown) == _squash("".join(shown)), (html, markdown)
        blocks = {token.type for renderer in _RENDERERS for token in renderer.parse(markdown)}
        assert blocks <= {"paragraph_open", "paragraph_close", "inline"}, (html, markdown)


@pytest.mark.parametrize("seed", range(5))
def test_random_references_in_text_are_not_embedded(tmp_path: Path, seed: int) -> None:
    rng = random.Random(seed)
    for _ in range(12):
        html: list[str] = []
        for _ in range(rng.randint(1, 4)):
            text = rng.choice(["(cid:logo)", "](cid:logo)", "![x](CID:logo)", "[x](cid:logo", 'src="cid:logo"'])
            parts: list[str] = []
            while text:
                cut = rng.randint(1, len(text))
                part, text = escape(text[:cut]), text[cut:]
                parts.append(rng.choice([part, f'<img src="q" alt="{part}">', f"<b>{part}</b>", f"<code>{part}</code>", f"<span>{part}</span>"]))
            block = rng.choice(["p", "h2", "pre", "li", "blockquote", "b"])
            html.append(f"<{block}>{''.join(parts)}</{block}>")
        body = _convert(tmp_path, _message("<p>a</p>" + "".join(html), "html", logo=True), embed_inline_images=True)

        assert "data:" not in body, (html, body)


@pytest.mark.parametrize("seed", range(20))
def test_random_plain_text_never_shows_an_image(seed: int) -> None:
    rng = random.Random(seed)
    atoms = [*_TEXT_ATOMS, "\n", "\n", "\n\n", "|", ":", "- ", "> ", "    ", "```", "~~~", "--|--", '"']
    for _ in range(60):
        text = "".join(rng.choice(atoms) for _ in range(rng.randint(3, 30)))
        markdown = escape_plain_text(text.strip()).replace("<", "&lt;")

        assert _images(markdown) == [], (text, markdown)
        # Nothing but backslashes is added, whatever the text is.
        assert re.sub(r"\\", "", markdown) == re.sub(r"\\", "", text.strip()).replace("<", "&lt;")


@pytest.mark.parametrize("unit", [" ", "\t", "\n", "\\", "\\ ", " \n", "[", "]", "![", "`", "<", "a:"])
@pytest.mark.parametrize("name", ["alt", "title"])
def test_cost_grows_with_the_size_of_an_attribute(name: str, unit: str) -> None:
    def cost(size: int) -> float:
        value = escape("x" + unit * (size // len(unit)) + "x").replace("\n", "&#10;").replace("\t", "&#9;")
        html = f'<p>![<img src="i" {name}="{value}"></p><h2><img src="i" {name}="{value}"></h2>'
        best = float("inf")
        for _ in range(3):
            started = time.process_time()
            convert_html_to_markdown(html)
            best = min(best, time.process_time() - started)
        return best

    small, large = cost(20_000), cost(160_000)

    # Eight times the text; quadratic work would take 64 times as long.
    assert large < max(small, 0.002) * 30, (small, large)


@pytest.mark.parametrize("unit", ["!", "![", "![x](", "!\\", "`![", "](", "[!](u ", "![x][", "<b>!</b>[", "\\<b>\\</b>", "www.", "www.<code>a</code>", "https://a&lt;", "www.a.b![r]", "https://t.example/a<code>x</code>", "https://t.example/a`x`", "\\*[a", "<code>\\[</code>"])
def test_cost_grows_with_the_size_of_the_text(unit: str) -> None:
    def cost(size: int) -> float:
        text = unit * (size // len(unit))
        best = float("inf")
        for _ in range(3):
            started = time.process_time()
            convert_html_to_markdown(f'<p><img src="i">{text}</p>')
            escape_plain_text(text)
            best = min(best, time.process_time() - started)
        return best

    small, large = cost(20_000), cost(160_000)

    # Eight times the text; quadratic work would take 64 times as long.
    assert large < max(small, 0.002) * 30, (small, large)


@pytest.mark.parametrize("unit", ["[", "]", "*", "_", "<", "*a ", "a_", "[a", "](", "\\*", "&", "https://t.example/*"])
@pytest.mark.parametrize(
    "around",
    [
        '<p><img src="i"><a href="l">{}</a></p>',
        '<p><img src="i"><a href="l" title="{}">x]</a></p>',
        '<p><img src="i"><a href="l" title="{}"> </a></p>',
        '<p><img src="i">https://t.example/<code>{}</code></p>',
        "<b><pre>[{}</pre></b>",
    ],
)
def test_cost_grows_with_the_size_of_a_label_a_title_and_former_code(around: str, unit: str) -> None:
    def cost(size: int) -> float:
        html = around.replace("{}", escape("x" + unit * (size // len(unit)) + "x"))
        best = float("inf")
        for _ in range(3):
            started = time.process_time()
            convert_html_to_markdown(html)
            best = min(best, time.process_time() - started)
        return best

    small, large = cost(20_000), cost(160_000)

    # Eight times the text; quadratic work would take 64 times as long.
    assert large < max(small, 0.002) * 30, (small, large)


@pytest.mark.parametrize(
    ("kind", "unit"),
    [("html", "www.a.b![r]"), ("plain", "www.a.b![r]"), ("html", "https://t.example/a<code>x</code>"), ("plain", "https://t.example/a`x`")],
)
def test_cost_grows_with_the_number_of_urls_in_one_word(kind: str, unit: str) -> None:
    def cost(count: int) -> float:
        text = unit * count
        best = float("inf")
        for _ in range(2):
            started = time.process_time()
            escape_plain_text(text) if kind == "plain" else convert_html_to_markdown(f"<p>{text}</p>")
            best = min(best, time.process_time() - started)
        return best

    small, large = cost(5_000), cost(40_000)

    # Eight times the text; quadratic work would take 64 times as long.
    assert large < max(small, 0.002) * 30, (small, large)


@pytest.mark.parametrize(
    ("html", "markdown"),
    [
        (
            f"https://t.example/(&lt;)<code>![x]({URL}) &lt;img src=x&gt;</code>",
            f"https\\://t.example/(<)`![x]({URL}) <img src=x>`",
        ),
        (
            f"https://t.example/(&lt;)<code>`![x]({URL}) &lt;img src=x&gt;</code>",
            f"https\\://t.example/(<)`` `![x]({URL}) <img src=x> ``",
        ),
        (
            "<p>| header |<br>| --- |<br>|<code>\\[x]|y</code>|</p>",
            "| header |  \n\\| --- |  \n|`\\[x]|y`|",
        ),
    ],
)
def test_url_through_angle_and_broken_table_code_without_text_brackets(html: str, markdown: str) -> None:
    assert convert_html_to_markdown(html) == markdown


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ('<img src="https://t.example/(cid:logo)">', "![](https://t.example/(cid:logo))"),
        ('<a href="https://t.example/(cid:logo)">a</a>', "[a](https://t.example/(cid:logo))"),
    ],
)
def test_cid_inside_non_cid_url_is_not_embedded(tmp_path: Path, html: str, expected: str) -> None:
    assert _convert(tmp_path, _message(html, "html", logo=True), embed_inline_images=True) == expected


def test_odd_trailing_backslash_before_code_span_is_doubled() -> None:
    sentinels = dict(zip(html_to_markdown_adapter._ROLES, [chr(0xE000 + i) for i in range(len(html_to_markdown_adapter._ROLES))]))
    restorer = html_to_markdown_adapter._MarkedText(sentinels)
    assert restorer.restore(f"\\`![x]({URL})`") == f"\\\\`![x]({URL})`"
    assert restorer.restore(f"https://t.example/a\\`![x]({URL})`") == f"https\\://t.example/a\\\\`![x]({URL})`"


@pytest.mark.parametrize(
    ("kind", "prefix", "suffix"),
    [("html", "<p>![a](u)*", "a</p>"), ("plain", "https://t.example/a", "a![x](u)")],
)
def test_cost_grows_linearly_on_long_backslash_runs(kind: str, prefix: str, suffix: str) -> None:
    def cost(count: int) -> float:
        text = prefix + "\\" * count + suffix
        best = float("inf")
        for _ in range(2):
            started = time.process_time()
            escape_plain_text(text) if kind == "plain" else convert_html_to_markdown(text)
            best = min(best, time.process_time() - started)
        return best

    small, large = cost(4_000), cost(32_000)

    # Eight times the text; quadratic work would take 64 times as long.
    assert large < max(small, 0.002) * 30, (small, large)


@pytest.mark.parametrize(
    ("html", "markdown"),
    [
        ('<p>https://a.example<img src="i"></p>', "https\\://a.example![](i)"),
        ('<p>https://a.example<a href="https://b.example">go</a></p>', "https\\://a.example[go](https://b.example)"),
        ('<p>www.a.example<img src="i" alt="x"></p>', "www\\.a.example![x](i)"),
        ('<p><a href="https://b.example">https://a.example<img src="i"></a></p>', "[https\\://a.example![](i)](https://b.example)"),
    ],
)
def test_bare_url_directly_before_real_image_or_link_is_unlinked(html: str, markdown: str) -> None:
    assert convert_html_to_markdown(html) == markdown


@pytest.mark.parametrize(
    ("text", "markdown"),
    [
        ("`[x]`https://a.example`c`", "`[x]`https\\://a.example`c`"),
        ("`https://x.example`https://a.example`c`", "`https://x.example`https\\://a.example`c`"),
        ("[go](https://a.example)![x](u)", "[go](https://a.example)!\\[x\\](u)"),
        ("[a [b](c)](https://a.example/![x](u))", "[a [b](c)](https\\://a.example/!\\[x\\](u))"),
    ],
)
def test_plain_unlinking_preserves_completed_code_and_links(text: str, markdown: str) -> None:
    assert escape_plain_text(text) == markdown


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ('<p>cid:logo <a href="https://a.example/&#37;EE%80%80">x</a></p>', "cid:logo [x](https://a.example/%EE%80%80)"),
        ('<p><img src="cid:logo"> <a href="https://a.example/&#37;EE%80%80">x</a></p>', f"![]({_DATA_URI}) [x](https://a.example/%EE%80%80)"),
        ('<p><img src="cid:logo"> <span>%EE</span><span>%80%80</span></p>', f"![]({_DATA_URI}) %EE%80%80"),
        ('<p><img src="cid:logo" title="t"></p>', f'![]({_DATA_URI} "t")'),
        ('<p><a href="cid:logo" title="t">hello</a></p>', f'[hello]({_DATA_URI} "t")'),
        ('<p><img src="cid:logo" title="(cid:logo)"></p>', f'![]({_DATA_URI} "(cid:logo)")'),
        ('<p><a href="https://t.example/a](cid:logo)">a</a></p>', "[a](https://t.example/a](cid:logo))"),
    ],
)
def test_cid_tagging_preserves_encoded_urls_and_titled_destinations(tmp_path: Path, html: str, expected: str) -> None:
    assert _convert(tmp_path, _message(html, "html", logo=True), embed_inline_images=True) == expected


def test_cid_tagging_scales_linearly_with_encoded_private_use_sequences() -> None:
    from urllib.parse import quote

    def cost(count: int) -> float:
        points = list(range(0xE000, 0xE000 + min(count, 0x1900))) + list(
            range(0xF0000, 0xF0000 + max(0, count - 0x1900))
        )
        html = '<p><img src="cid:logo">' + "".join(quote(chr(cp)) for cp in points) + "</p>"
        best = float("inf")
        for _ in range(2):
            started = time.process_time()
            pipeline_mod._tag_cid_elements(html, data_uris={"logo": _DATA_URI}, stripped_cids=set())
            best = min(best, time.process_time() - started)
        return best

    small, large = cost(4_000), cost(16_000)

    # Four times the input; quadratic selection would take ~16 times as long.
    assert large < max(small, 0.002) * 12, (small, large)


def test_backslashes_before_emphasis_delimiters_in_escaped_image_stay_visible() -> None:
    markdown = convert_html_to_markdown(r"<p>![\*x\*](u)</p>")

    assert _images(markdown) == []
    assert _visible(markdown) == r"![\*x\*](u)"


def test_cid_tagging_handles_oversized_marker_digit_runs(tmp_path: Path) -> None:
    huge = "dlcid" + ("9" * 5_000) + "-"
    html = f'<p><img src="cid:logo"> dlcid0- {huge}</p>'

    body = _convert(tmp_path, _message(html, "html", logo=True), embed_inline_images=True)

    assert body == f"![]({_DATA_URI}) dlcid0- {huge}"
