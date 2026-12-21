"""Text a sender wrote is never a live Markdown image; only an img element is."""

from __future__ import annotations

import base64
import random
import re
import time
from email.message import EmailMessage
from html import escape
from pathlib import Path

import pytest
from markdown_it import MarkdownIt

from dead_letter.core import ConvertOptions, convert, convert_to_bundle, html_to_markdown_adapter
from dead_letter.core import _pipeline as pipeline_mod
from dead_letter.core.html_to_markdown_adapter import convert_html_to_markdown
from dead_letter.core.plain_fences import escape_plain_text
from dead_letter.core.render import attached_message_header

URL = "https://t.example/p.gif"
_PNG = b"\x89PNG\r\n\x1a\n" + bytes(32)
_DATA_URI = "data:image/png;base64," + base64.b64encode(_PNG).decode()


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


_DEFINITION = f"\n\n[r]: {URL}\n"


@pytest.mark.parametrize("spelling", ["![x][r]", "![r][]", "![r]", "![x [r]][r]", "!\\[r]", "\\![r]"])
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
        options = ConvertOptions(include_raw_html=True, embed_inline_images=embed)
        result = convert(source, output=tmp_path / f"{embed}.md", options=options)
        assert result.output is not None
        outputs.append(result.output.read_text(encoding="utf-8").split("\n---\n", 1)[0])

    assert outputs[0] == outputs[1]


def test_bundle_keeps_literal_references(tmp_path: Path) -> None:
    source = tmp_path / "m.eml"
    source.write_bytes(_message(_CID_HTML, "html", logo=True).as_bytes())

    bundle = convert_to_bundle(source, bundle_root=tmp_path / "out", source_handling="copy")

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


@pytest.mark.parametrize("unit", ["!", "![", "![x](", "!\\", "`![", "](", "[!](u ", "![x][", "<b>!</b>[", "\\<b>\\</b>"])
def test_cost_grows_with_the_size_of_the_text(unit: str) -> None:
    def cost(size: int) -> float:
        text = unit * (size // len(unit))
        best = float("inf")
        for _ in range(3):
            started = time.perf_counter()
            convert_html_to_markdown(f'<p><img src="i">{text}</p>')
            escape_plain_text(text)
            best = min(best, time.perf_counter() - started)
        return best

    small, large = cost(20_000), cost(160_000)

    # Eight times the text; quadratic work would take 64 times as long.
    assert large < max(small, 0.002) * 30, (small, large)
