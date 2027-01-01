from __future__ import annotations

import html
import os
import re
import tempfile
from email.message import EmailMessage
from pathlib import Path

import pytest
from markdown_it import MarkdownIt

from dead_letter.core import _pipeline, convert
from dead_letter.core.render import render_markdown, serialize_markdown
from dead_letter.core.types import (
    ConvertOptions,
    ParsedEmail,
    ThreadedContent,
    ThreadMode,
    Zone,
    ZoneKind,
)


def _parsed_email() -> ParsedEmail:
    return ParsedEmail(
        source=Path("tests/core/fixtures/plain_text.eml"),
        subject="Plain Text Fixture",
        sender="alice@example.com",
        date="2026-03-05T09:00:00+00:00",
        text_body="Hello",
        html_body=None,
        headers={"Subject": "Plain Text Fixture"},
        attachments=["agenda.pdf"],
    )


def test_render_markdown_builds_front_matter_and_body() -> None:
    parsed = _parsed_email()
    threaded = ThreadedContent(
        zones=[
            Zone(kind=ZoneKind.BODY, content="Body text"),
            Zone(kind=ZoneKind.QUOTED, content="Older message"),
        ]
    )

    rendered = render_markdown(parsed, threaded, calendar_summaries=["Fixture Meeting"])

    assert rendered.front_matter["subject"] == "Plain Text Fixture"
    assert rendered.front_matter["sender"] == "alice@example.com"
    assert rendered.front_matter["attachments"] == ["agenda.pdf"]
    assert "Fixture Meeting" in rendered.front_matter["calendar"]
    assert "Body text" in rendered.body
    assert "Older message" not in rendered.body


def test_render_markdown_falls_back_to_quoted_zones_when_no_body_zones_exist() -> None:
    parsed = _parsed_email()
    threaded = ThreadedContent(
        zones=[Zone(kind=ZoneKind.QUOTED, content="Only quoted message")]
    )

    rendered = render_markdown(parsed, threaded)

    assert rendered.body == "Only quoted message"


def test_render_markdown_escapes_plain_text_html_tags() -> None:
    parsed = _parsed_email()
    threaded = ThreadedContent(
        zones=[
            Zone(
                kind=ZoneKind.BODY,
                content="<script>alert(1)</script>\n<img src=x onerror=alert(2)>",
            ),
        ]
    )

    rendered = render_markdown(parsed, threaded)

    assert "<script>" not in rendered.body
    assert "<img" not in rendered.body
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered.body
    assert "&lt;img src=x onerror=alert(2)&gt;" in rendered.body


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("From: Vendor <vendor@example.net>", "From: Vendor <vendor@example.net>"),
        ("<first.last+tag@sub.example.net>", "<first.last+tag@sub.example.net>"),
        ("See <https://example.com/a?b=1>.", "See &lt;https://example.com/a?b=1&gt;."),
        ("<httpſ://x/onmouseover=alert(1)>", "&lt;httpſ://x/onmouseover=alert(1)&gt;"),
        ("<a@b.Ktest>", "&lt;a@b.Ktest&gt;"),
        ("<sales%2Bvip@example.net>", "&lt;sales%2Bvip@example.net&gt;"),
        ("<svg/onload=location=name//@x.test>", "&lt;svg/onload=location=name//@x.test&gt;"),
        ("<a@b.test onclick=alert(1)>", "&lt;a@b.test onclick=alert(1)&gt;"),
        ('<a@b.test"onclick=x>', '&lt;a@b.test"onclick=x&gt;'),
        ("<javascript:alert(1)>", "&lt;javascript:alert(1)&gt;"),
        ("<a@b.test><img src=x>", "<a@b.test>&lt;img src=x&gt;"),
        ("<a&amp;b@c.test> & <x>", "&lt;a&amp;amp;b@c.test&gt; &amp; &lt;x&gt;"),
    ],
)
def test_render_markdown_keeps_only_safe_plain_text_autolinks(text: str, expected: str) -> None:
    threaded = ThreadedContent(zones=[Zone(kind=ZoneKind.BODY, content=text)])

    assert render_markdown(_parsed_email(), threaded).body == expected


@pytest.mark.parametrize(
    "text",
    [
        "`<img src=x onerror=a>``",
        "\\`<img src=x onerror=a>`",
        "`a\nx` <img src=x onerror=a> `",
        "```x`\n<img src=x onerror=a>\n```",
        "```\n    ```\n```\n<img src=x onerror=a>",
        "- item\n  ```\n<img src=x onerror=a>",
        "x\u2028```\n<img src=x onerror=a>",
        "`a\n\xa0\nx` <img src=x onerror=a> `",
        "```\n<img src=x onerror=a>",
        "`<img src=x onerror=a> | `\n--- | ---",
        "`<img src=x onerror=a>`\x02``x``",
        "hello\n    <img src=x onerror=a>",
    ],
)
def test_render_markdown_escapes_plain_text_regardless_of_markdown_code_syntax(text: str) -> None:
    # Which regions a renderer treats as code depends on context this layer
    # cannot see, so code-looking plain text gets no exemption.
    threaded = ThreadedContent(zones=[Zone(kind=ZoneKind.BODY, content=text)])

    body = render_markdown(_parsed_email(), threaded).body

    assert "<" not in body
    assert "&lt;img src=x onerror=a&gt;" in body


def test_render_markdown_escapes_plain_text_markdown_code_regions() -> None:
    parsed = _parsed_email()
    threaded = ThreadedContent(
        zones=[
            Zone(
                kind=ZoneKind.BODY,
                content=(
                    "Inline code `<div>` is escaped too.\n\n"
                    "```html\n"
                    "<div>fixture</div>\n"
                    "```"
                ),
            ),
        ]
    )

    rendered = render_markdown(parsed, threaded)

    assert rendered.body == (
        "Inline code `&lt;div&gt;` is escaped too.\n\n```html\n&lt;div&gt;fixture&lt;/div&gt;\n```"
    )


def test_render_structured_escapes_heading_fields_before_joining() -> None:
    threaded = ThreadedContent(
        zones=[
            Zone(kind=ZoneKind.BODY, content="Latest body"),
            Zone(
                kind=ZoneKind.QUOTED,
                content="prior",
                metadata={
                    "attribution_from": "`Alice",
                    "attribution_date": "`<img src=x onerror=a>`",
                },
            ),
        ]
    )

    rendered = render_markdown(
        _parsed_email(), threaded, options=ConvertOptions(thread_mode=ThreadMode.STRUCTURED)
    )

    assert "## From `Alice (`&lt;img src=x onerror=a&gt;`)" in rendered.body


def test_render_structured_escapes_plain_text_thread_metadata_and_body() -> None:
    parsed = _parsed_email()
    threaded = ThreadedContent(
        zones=[
            Zone(kind=ZoneKind.BODY, content="Latest body"),
            Zone(
                kind=ZoneKind.QUOTED,
                content="<img src=x onerror=alert(2)>",
                metadata={
                    "attribution_from": "<b>Alice</b>",
                    "attribution_date": "<script>alert(1)</script>",
                },
            ),
        ]
    )

    rendered = render_markdown(
        parsed, threaded, options=ConvertOptions(thread_mode=ThreadMode.STRUCTURED)
    )

    assert "## From &lt;b&gt;Alice&lt;/b&gt; (&lt;script&gt;alert(1)&lt;/script&gt;)" in rendered.body
    assert "&lt;img src=x onerror=alert(2)&gt;" in rendered.body
    assert "<b>Alice</b>" not in rendered.body
    assert "<img" not in rendered.body


def test_serialize_markdown_emits_yaml_front_matter() -> None:
    parsed = _parsed_email()
    threaded = ThreadedContent(zones=[Zone(kind=ZoneKind.BODY, content="Only body")])

    document = serialize_markdown(render_markdown(parsed, threaded))

    assert document.startswith("---\n")
    assert "subject: Plain Text Fixture" in document
    assert "Only body" in document


def test_serialize_markdown_body_hr_does_not_create_second_front_matter() -> None:
    parsed = _parsed_email()
    threaded = ThreadedContent(zones=[Zone(kind=ZoneKind.BODY, content="---\nnot yaml")])

    document = serialize_markdown(render_markdown(parsed, threaded))

    parts = document.split("---\n", 2)
    assert len(parts) == 3
    assert parts[0] == ""
    assert parts[2] == "\n---\nnot yaml\n"


def test_render_markdown_accepts_options_keyword() -> None:
    parsed = _parsed_email()
    threaded = ThreadedContent(zones=[Zone(kind=ZoneKind.BODY, content="Body")])

    rendered = render_markdown(parsed, threaded, options=ConvertOptions())

    assert "Body" in rendered.body


def test_render_markdown_latest_mode_byte_identical_to_no_options() -> None:
    parsed = _parsed_email()
    threaded = ThreadedContent(
        zones=[
            Zone(kind=ZoneKind.BODY, content="Body"),
            Zone(kind=ZoneKind.QUOTED, content="Older"),
        ]
    )

    no_opts = render_markdown(parsed, threaded)
    latest = render_markdown(parsed, threaded, options=ConvertOptions(thread_mode=ThreadMode.LATEST))

    assert no_opts.body == latest.body
    assert no_opts.front_matter == latest.front_matter


def test_render_structured_emits_per_message_sections() -> None:
    parsed = _parsed_email()
    threaded = ThreadedContent(
        zones=[
            Zone(kind=ZoneKind.BODY, content="Latest body"),
            Zone(
                kind=ZoneKind.QUOTED,
                content="prior 1 body",
                metadata={
                    "attribution_from": "Alice <alice@example.com>",
                    "attribution_date": "Mar 5, 2026",
                },
            ),
            Zone(
                kind=ZoneKind.QUOTED,
                content="prior 2 body",
                metadata={
                    "attribution_from": "Bob <bob@example.com>",
                    "attribution_date": "Mar 4, 2026",
                },
            ),
        ]
    )

    rendered = render_markdown(
        parsed, threaded, options=ConvertOptions(thread_mode=ThreadMode.STRUCTURED)
    )

    assert "Latest body" in rendered.body
    assert "## From Alice <alice@example.com> (Mar 5, 2026)" in rendered.body
    assert "## From Bob <bob@example.com> (Mar 4, 2026)" in rendered.body
    assert "prior 1 body" in rendered.body
    assert "prior 2 body" in rendered.body
    assert rendered.front_matter["thread_messages"] == 2


@pytest.mark.parametrize(
    "metadata,expected_header",
    [
        ({"attribution_from": "Alice"}, "## From Alice"),
        ({"attribution_from": "Alice", "attribution_date": "Mar 5"}, "## From Alice (Mar 5)"),
        (
            {"attribution_from": "Alice", "attribution_subject": "Re: x"},
            "## From Alice — Re: x",
        ),
        (
            {"attribution_from": "Alice", "attribution_date": "Mar 5", "attribution_subject": "Re: x"},
            "## From Alice (Mar 5) — Re: x",
        ),
        ({}, "## Earlier message"),
        ({"attribution_date": "Mar 5"}, "## Earlier message"),
        ({"attribution_subject": "Re: x"}, "## Earlier message"),
        ({"thread_render": "degenerate"}, "## Earlier in thread"),
    ],
)
def test_render_section_header_ladder(metadata: dict[str, str], expected_header: str) -> None:
    parsed = _parsed_email()
    threaded = ThreadedContent(
        zones=[
            Zone(kind=ZoneKind.BODY, content="Latest"),
            Zone(kind=ZoneKind.QUOTED, content="prior body", metadata=metadata),
        ]
    )

    rendered = render_markdown(
        parsed, threaded, options=ConvertOptions(thread_mode=ThreadMode.STRUCTURED)
    )

    assert expected_header in rendered.body


from dead_letter.core.types import ThreadOrder


def _two_prior_threaded() -> ThreadedContent:
    return ThreadedContent(
        zones=[
            Zone(kind=ZoneKind.BODY, content="Latest"),
            Zone(
                kind=ZoneKind.QUOTED,
                content="middle body",
                metadata={"attribution_from": "Middle"},
            ),
            Zone(
                kind=ZoneKind.QUOTED,
                content="oldest body",
                metadata={"attribution_from": "Oldest"},
            ),
        ]
    )


def test_render_structured_oldest_first_reverses_zone_order() -> None:
    parsed = _parsed_email()
    rendered = render_markdown(
        parsed,
        _two_prior_threaded(),
        options=ConvertOptions(
            thread_mode=ThreadMode.STRUCTURED, thread_order=ThreadOrder.OLDEST_FIRST
        ),
    )

    oldest = rendered.body.index("## From Oldest")
    middle = rendered.body.index("## From Middle")
    assert oldest < middle


def test_render_structured_latest_first_preserves_zone_order() -> None:
    parsed = _parsed_email()
    rendered = render_markdown(
        parsed,
        _two_prior_threaded(),
        options=ConvertOptions(
            thread_mode=ThreadMode.STRUCTURED, thread_order=ThreadOrder.LATEST_FIRST
        ),
    )

    middle = rendered.body.index("## From Middle")
    oldest = rendered.body.index("## From Oldest")
    assert middle < oldest


def test_render_structured_uses_quoted_original_in_fallback_case() -> None:
    parsed = _parsed_email()
    threaded = ThreadedContent(
        zones=[
            Zone(
                kind=ZoneKind.QUOTED,
                content="stripped post-annotation body",
                metadata={
                    "_quoted_original": "On X wrote:\nstripped post-annotation body",
                    "attribution_from": "X",
                },
            )
        ]
    )

    rendered = render_markdown(
        parsed, threaded, options=ConvertOptions(thread_mode=ThreadMode.STRUCTURED)
    )

    assert "On X wrote:\nstripped post-annotation body" in rendered.body
    assert "## From X" not in rendered.body
    assert "thread_messages" not in rendered.front_matter


def test_render_structured_skips_empty_quoted_zones() -> None:
    parsed = _parsed_email()
    threaded = ThreadedContent(
        zones=[
            Zone(kind=ZoneKind.BODY, content="Latest body"),
            Zone(
                kind=ZoneKind.QUOTED,
                content="",
                metadata={"attribution_from": "Alice"},
            ),
            Zone(
                kind=ZoneKind.QUOTED,
                content="real body",
                metadata={"attribution_from": "Bob"},
            ),
        ]
    )

    rendered = render_markdown(
        parsed, threaded, options=ConvertOptions(thread_mode=ThreadMode.STRUCTURED)
    )

    assert "## From Alice" not in rendered.body
    assert "## From Bob" in rendered.body
    assert rendered.front_matter["thread_messages"] == 1


def test_render_structured_fallback_byte_identical_to_latest() -> None:
    parsed = _parsed_email()
    original = "On X wrote:\nbody"
    structured_zones = ThreadedContent(
        zones=[
            Zone(
                kind=ZoneKind.QUOTED,
                content="body",
                metadata={"_quoted_original": original, "attribution_from": "X"},
            )
        ]
    )
    latest_zones = ThreadedContent(
        zones=[Zone(kind=ZoneKind.QUOTED, content=original)]
    )

    structured = render_markdown(
        parsed, structured_zones, options=ConvertOptions(thread_mode=ThreadMode.STRUCTURED)
    )
    latest = render_markdown(parsed, latest_zones, options=ConvertOptions())

    assert structured.body == latest.body


# HTML-sourced text gets the plain-text guarantee: it never becomes markup.
_COMMONMARK = MarkdownIt("commonmark")
_COMMONMARK.validateLink = lambda _url: True
_HOSTILE_TEXT = [
    "<img src=x onerror=alert(1)>",
    "<script>alert(1)</script>",
    "<iframe src=javascript:alert(1)>",
    "<svg onload=alert(1)>",
    "</p><img src=x onerror=alert(1)>",
    "<!-- comment -->",
    "<?php echo 1 ?>",
    "<![CDATA[x]]>",
    "<!DOCTYPE html>",
    "<pre>x",
    "<div onclick=alert(1)>",
    "<javascript:alert(1)>",
    "<JaVaScRiPt:alert(1)>",
    "<data:text/html,x>",
    "<vbscript:msgbox(1)>",
]
_LESS_THAN_FORMS = ["&lt;", "&#60;", "&#x3c;", "&LT;", "&lt"]


def _html_text(text: str, less_than: str) -> str:
    return text.replace("&", "&amp;").replace("<", less_than).replace(">", "&gt;")


_SPLITS = {
    "none": lambda e, t: e(t),
    "span": lambda e, t: f"{e(t[:1])}<span>{e(t[1:])}</span>",
    "empty-span": lambda e, t: f"{e(t[:1])}<span></span>{e(t[1:])}",
    "b": lambda e, t: f"{e(t[:1])}<b>{e(t[1:])}</b>",
    "i": lambda e, t: f"{e(t[:1])}<i>{e(t[1:])}</i>",
    "a": lambda e, t: f'{e(t[:1])}<a href="https://example.com/">{e(t[1:4])}</a>{e(t[4:])}',
    "font": lambda e, t: f"{e(t[:1])}<font>{e(t[1:])}</font>",
    "comment": lambda e, t: f"{e(t[:1])}<!-- c -->{e(t[1:])}",
    "nested": lambda e, t: f"<span>{e(t[:1])}</span><span><b><i>{e(t[1:])}</i></b></span>",
    "tag-name": lambda e, t: f"{e(t[:3])}<span>{e(t[3:])}</span>",
    "br": lambda e, t: f"line<br>{e(t)}",
    "soft-break": lambda e, t: f"line\n{e(t)}",
    "br-split": lambda e, t: f"{e(t[:1])}<br>{e(t[1:])}",
}


def _converted_body(html_body: str) -> str:
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "bob@example.com"
    msg["Subject"] = "Test"
    msg.set_content(html_body, subtype="html")
    with tempfile.TemporaryDirectory() as tmp:
        eml = Path(tmp, "message.eml")
        eml.write_bytes(bytes(msg))
        result = convert(eml, output=Path(tmp, "message.md"))
        assert result.success, result.error
        return Path(result.output).read_text(encoding="utf-8").split("\n---\n", 1)[1].strip()


def _live_markup(markdown: str) -> list[tuple[str, str]]:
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


def _rendered_text(markdown: str) -> str:
    text = html.unescape(re.sub(r"<[^>]*>", "", _COMMONMARK.render(markdown)))
    return " ".join(text.split())


@pytest.mark.parametrize("split", sorted(_SPLITS))
def test_html_text_never_becomes_markup_whatever_splits_it(split: str) -> None:
    cases = [(text, less_than) for text in _HOSTILE_TEXT for less_than in _LESS_THAN_FORMS]
    paragraphs = [
        f"<p>{index}: {_SPLITS[split](lambda part, lt=less_than: _html_text(part, lt), text)}</p>"
        for index, (text, less_than) in enumerate(cases)
    ]

    body = _converted_body("".join(paragraphs))

    assert _live_markup(body) == []
    rendered = _rendered_text(body)
    for index, (text, _less_than) in enumerate(cases):
        # The text survives as text (comments are the only markup HTML drops).
        if split == "comment":
            continue
        assert "".join(f"{index}: {text}".split()) in "".join(rendered.replace("line ", "").split())


@pytest.mark.parametrize("element", ["pre", "code"])
def test_html_code_text_stays_verbatim_inside_code(element: str) -> None:
    body = _converted_body(
        "".join(f"<p>{i}</p><{element}>{_html_text(text, '&lt;')}</{element}>" for i, text in enumerate(_HOSTILE_TEXT))
    )

    assert _live_markup(body) == []
    tokens = _COMMONMARK.parse(body)
    code = [token.content for token in tokens if token.type == "fence"]
    code += [child.content for token in tokens for child in token.children or [] if child.type == "code_inline"]
    expected = [f"{text}\n" for text in _HOSTILE_TEXT] if element == "pre" else _HOSTILE_TEXT
    assert code == expected


@pytest.mark.parametrize("element", ["code", "pre"])
@pytest.mark.parametrize("divs", [505, 520])
def test_html_code_text_below_the_depth_limit_is_plain_text(element: str, divs: int) -> None:
    payload = "<javascript:alert(1)> <https://evil.example/x> <img src=x onerror=alert(1)>"
    body = _converted_body(
        "<p>top</p>" + "<div>" * divs + f"<{element}>{_html_text(payload, '&lt;')}</{element}>" + "</div>" * divs
    )

    tokens = [token for parent in _COMMONMARK.parse(body) for token in (parent, *(parent.children or []))]
    # The body has no link of its own: no link of any scheme may appear.
    assert [token.type for token in tokens if token.type in {"html_block", "html_inline", "link_open"}] == []
    if divs < 509:
        assert _code_texts(body) == [payload + ("\n" if element == "pre" else "")]
    else:
        assert _code_texts(body) == []
        assert payload in _rendered_text(body)


def test_html_pre_lines_do_not_depend_on_changes_to_other_text() -> None:
    for newlines in (1, 2, 3, 4):
        pre = "<pre>" + "\n" * newlines + "line</pre>"
        changed = _converted_body("<p>a &lt; b</p>" + pre)
        unchanged = _converted_body("<p>a b</p>" + pre)

        assert _code_texts(changed) == _code_texts(unchanged), newlines


def test_html_body_split_less_than_reproduction_is_inert() -> None:
    body = _converted_body(
        "<p>&lt;<span>img src=x onerror=alert(1)&gt;</span></p>"
        "<p>&lt;<span>script&gt;alert(2)&lt;</span>/script&gt;</p>"
        "<p>&lt;javascript:alert(3)&gt;</p>"
        "<p>&lt;img src=x onerror=alert(4)&gt;</p>"
    )

    assert body == (
        "\\<img src=x onerror=alert(1)>\n\n"
        "\\<script>alert(2)\\</script>\n\n"
        "\\<javascript:alert(3)>\n\n"
        "\\<img src=x onerror=alert(4)>"
    )


def test_html_body_reply_label_in_pre_keeps_fences_paired() -> None:
    body = _converted_body(
        "<p>See the log below.</p>"
        "<pre>**From:** build-bot\nstep 1 ok</pre>"
        "<p>Middle paragraph.</p>"
        "<pre>&lt;img src=x onerror=alert(1)&gt;</pre>"
        "<p>End.</p>"
    )

    assert body == (
        "See the log below.\n\n```\n**From:** build-bot\nstep 1 ok\n```\n\n"
        "Middle paragraph.\n\n```\n<img src=x onerror=alert(1)>\n```\n\nEnd."
    )
    assert _live_markup(body) == []


def test_html_body_list_lines_inside_a_longer_fence_are_verbatim() -> None:
    fence = "`" * 3
    body = _converted_body(f"<p>Steps:</p><pre>{fence}\n1. step\n  - detail\n{fence}</pre>")

    assert body == "Steps:\n\n````\n```\n1. step\n  - detail\n```\n````"



# Fenced code from an HTML body stays one block through history splitting,
# cleanup and rendering, in every thread mode and order.
_FENCE_PAYLOADS = [
    "<img src=x onerror=alert(1)>",
    "<script>alert(2)</script>",
    "<javascript:alert(3)>",
]
_HISTORY_TEXT = {
    "outlook": "-----Original Message-----\nFrom: Bob\nSent: Monday, March 2, 2026 9:00 AM\nTo: Alice\nSubject: Old",
    "header-block": "From: Bob <bob@example.com>\nSent: Monday, March 2, 2026 9:00 AM\nTo: Alice\nSubject: Old",
    "bold-labels": "**From:** Bob\n**Sent:** Monday, March 2, 2026 9:00 AM\n**To:** Alice",
    "on-wrote": "On Mon, Mar 2, 2026 at 9:00 AM Bob <bob@example.com> wrote:",
    "forwarded": (
        "---------- Forwarded message ---------\nFrom: Bob <bob@example.com>\n"
        "Date: Mon, Mar 2, 2026 at 9:00 AM\nSubject: Old\nTo: Alice"
    ),
    "quote-markers": "> quoted\n>> deeper\n>\n> > spaced",
    "signature": "-- \nBob",
    "disclaimer": "CONFIDENTIALITY NOTICE: keep this",
}
_HISTORY_HTML = {
    "outlook": (
        "<p>-----Original Message-----<br>From: Carol<br>Sent: Sunday, March 1, 2026 8:00 AM"
        "<br>To: Alice<br>Subject: Older</p>"
    ),
    "on-wrote": "<p>On Sun, Mar 1, 2026 at 8:00 AM Carol &lt;carol@example.com&gt; wrote:</p>",
    "forwarded": (
        "<p>---------- Forwarded message ---------<br>From: Carol &lt;carol@example.com&gt;"
        "<br>Date: Sun, Mar 1, 2026 at 8:00 AM<br>Subject: Older<br>To: Alice</p>"
    ),
    "signature": "<p>-- <br>Carol</p>",
}
_PRE_CONTAINERS = {
    "pre": lambda inner: f"<pre>{inner}</pre>",
    "blockquote": lambda inner: f"<blockquote><p>quoted</p><pre>{inner}</pre></blockquote>",
    "nested-blockquote": lambda inner: f"<blockquote><blockquote><pre>{inner}</pre></blockquote></blockquote>",
    "list-item": lambda inner: f"<ul><li>item<pre>{inner}</pre></li><li>next</li></ul>",
}
_THREAD_OPTIONS = [
    {"thread_mode": mode, "thread_order": order}
    for mode in ("latest", "structured")
    for order in ("latest-first", "oldest-first")
]
_FENCE = "\x60" * 3


def _converted_html(html_body: str, **options: object) -> str:
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "bob@example.com"
    msg["Subject"] = "Test"
    msg.set_content(html_body, subtype="html")
    with tempfile.TemporaryDirectory() as tmp:
        eml = Path(tmp, "message.eml")
        eml.write_bytes(bytes(msg))
        result = convert(eml, output=Path(tmp, "message.md"), options=ConvertOptions(**options))
        assert result.success, result.error
        return Path(result.output).read_text(encoding="utf-8").split("\n---\n", 1)[1].strip()


def _code_texts(markdown: str) -> list[str]:
    tokens = _COMMONMARK.parse(markdown)
    texts = [token.content for token in tokens if token.type in {"fence", "code_block"}]
    texts += [child.content for token in tokens for child in token.children or [] if child.type == "code_inline"]
    return texts


def _unclosed_fences(markdown: str) -> list[int]:
    """Opening lines of fences that end without a closing fence line."""
    lines = markdown.split("\n")
    unclosed = []
    for token in _COMMONMARK.parse(markdown):
        if token.type != "fence":
            continue
        first, end = token.map
        last = lines[end - 1].lstrip(" >")
        run = len(last) - len(last.lstrip(token.markup[0]))
        if end - 1 == first or run < len(token.markup) or last[run:].strip(" \t"):
            unclosed.append(first)
    return unclosed


def _assert_code_stays_code(markdown: str, payloads: list[str]) -> None:
    assert _live_markup(markdown) == []
    assert _unclosed_fences(markdown) == []
    code = _code_texts(markdown)
    for payload in payloads:
        assert markdown.count(payload) == sum(text.count(payload) for text in code), payload


def _escaped(text: str) -> str:
    return html.escape(text, quote=False)


def _history_layouts(container: str, shape: str) -> dict[str, str]:
    wrap = _PRE_CONTAINERS[container]
    text = _HISTORY_TEXT[shape]
    outer = _HISTORY_HTML.get(shape, _HISTORY_HTML["outlook"])
    payload = "\n".join(_FENCE_PAYLOADS)
    return {
        "inside": "<p>Hi</p>" + wrap(_escaped(f"{text}\n{payload}\n{text}\ntail")),
        "label-first": "<p>Hi</p>" + wrap(_escaped(f"{text}\n{payload}")) + "<p>After.</p>",
        "around": "<p>Hi</p>" + outer + wrap(_escaped(f"{text}\n{payload}")),
        "interleaved": (
            "<p>Hi</p>" + wrap(_escaped(payload)) + outer + wrap(_escaped(f"{text}\n{payload}"))
            + _HISTORY_HTML["on-wrote"] + wrap(_escaped(f"{payload}\n{text}"))
        ),
    }


@pytest.mark.parametrize("container", sorted(_PRE_CONTAINERS))
@pytest.mark.parametrize("layout", ["inside", "label-first", "around", "interleaved"])
def test_html_fenced_code_survives_history_splitting(container: str, layout: str) -> None:
    for shape in sorted(_HISTORY_TEXT):
        html_body = _history_layouts(container, shape)[layout]
        for options in _THREAD_OPTIONS:
            body = _converted_html(html_body, strip_signatures=True, strip_disclaimers=True, **options)
            try:
                _assert_code_stays_code(body, _FENCE_PAYLOADS)
            except AssertionError as error:
                raise AssertionError(f"{shape} {options}: {error}\n{body}") from error


def test_html_pre_holding_outlook_history_stays_one_code_block() -> None:
    # A pre holding two Outlook header blocks was split inside the fence, so
    # oldest-first output moved the code after the fence closed.
    block = "-----Original Message-----\nFrom: Bob{n}\nSent: Monday, March {n}, 2026 9:00 AM\nTo: A\nSubject: S{n}\n\n{extra}\n"
    html_body = (
        "<p>Hi</p><pre>" + block.format(n=2, extra="&lt;img src=x onerror=alert(1)&gt;")
        + block.format(n=1, extra="tail") + "</pre>"
    )
    for order in ("latest-first", "oldest-first"):
        body = _converted_html(html_body, thread_mode="structured", thread_order=order)

        assert _live_markup(body) == []
        assert body == (
            f"Hi\n\n{_FENCE}\n" + block.format(n=2, extra="<img src=x onerror=alert(1)>")
            + block.format(n=1, extra="tail") + _FENCE
        )


def test_html_history_between_two_pre_blocks_still_splits() -> None:
    html_body = (
        "<p>Reply.</p><pre>&lt;img src=x onerror=alert(1)&gt;</pre>"
        + _HISTORY_HTML["outlook"]
        + "<p>Older text.</p><pre>&lt;script&gt;alert(2)&lt;/script&gt;</pre>"
    )
    for order in ("latest-first", "oldest-first"):
        body = _converted_html(html_body, thread_mode="structured", thread_order=order)

        _assert_code_stays_code(body, _FENCE_PAYLOADS)
        assert "## From Carol (Sunday, March 1, 2026 8:00 AM) — Older" in body
        reply, history = body.split("## From Carol", 1)
        if order == "oldest-first":
            history, reply = body.split("## From Carol", 1)[1], body
        assert "alert(2)" in history
        assert "alert(1)" in reply

    latest = _converted_html(html_body)
    assert "alert(1)" in latest and "alert(2)" not in latest


def test_html_pre_follows_the_quote_depth_of_its_zone() -> None:
    code = f"> not a marker\n<img src=x onerror=alert(1)>\n\n>>>\n-- \n{_FENCE}\n~~~\n"
    html_body = (
        "<p>Reply.</p>" + _HISTORY_HTML["on-wrote"]
        + "<blockquote><p>Outer.</p><blockquote><p>Inner.</p>"
        f"<pre>{_escaped(code)}</pre>"
        "<p>After.</p></blockquote></blockquote>"
    )
    for options in _THREAD_OPTIONS:
        body = _converted_html(html_body, strip_signatures=True, **options)

        _assert_code_stays_code(body, _FENCE_PAYLOADS)
        if options["thread_mode"] == "structured":
            assert code in _code_texts(body)
    structured = _converted_html(html_body, thread_mode="structured")
    # The attribution parser strips every quote level while keeping blank
    # quoted lines as paragraph breaks, so the block moves to the top level with its text.
    assert structured.endswith(
        f"\n\nOuter.\n\nInner.\n\n{_FENCE}\x60\n{code}{_FENCE}\x60\n\nAfter."
    )


def test_html_pre_left_open_by_the_html_stays_code() -> None:
    html_body = "<p>Hi</p>" + _HISTORY_HTML["outlook"] + "<p>Old.</p><pre>-- \n&lt;img src=x onerror=alert(1)&gt;"
    for options in _THREAD_OPTIONS:
        body = _converted_html(html_body, strip_signatures=True, **options)

        _assert_code_stays_code(body, _FENCE_PAYLOADS)


@pytest.mark.parametrize(
    "text",
    [
        "\U000f0000\U000f00000\U000f0000",
        "\U000f0000 1 \U000f0000\n\U000f0001\U000f00010\U000f0001",
        "\\1 \\g<0> \\' \\&",
    ],
)
def test_html_pre_with_placeholder_like_text_round_trips(text: str) -> None:
    html_body = (
        "<p>Reply.</p>" + _HISTORY_HTML["outlook"]
        + f"<pre>{_escaped(text)}\n&lt;img src=x onerror=alert(1)&gt;</pre><pre>second</pre>"
    )
    for options in _THREAD_OPTIONS:
        body = _converted_html(html_body, **options)

        _assert_code_stays_code(body, _FENCE_PAYLOADS)
        if options["thread_mode"] == "structured":
            assert f"{text}\n<img src=x onerror=alert(1)>\n" in _code_texts(body)
            assert "second\n" in _code_texts(body)


@pytest.mark.parametrize(
    "separator",
    ["\u2028", "\u2029", "\x85", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x00", " ", "　"],
)
def test_html_pre_with_unusual_line_and_space_characters_stays_code(separator: str) -> None:
    code = (
        f"a{separator}{_FENCE}\n{_FENCE}{separator}\n{separator}{_FENCE}\n"
        f"-----Original Message-----{separator}\n&lt;img src=x onerror=alert(1)&gt;"
    )
    html_body = (
        "<p>Reply.</p>" + _HISTORY_HTML["on-wrote"]
        + f"<blockquote><p>On{separator}{_FENCE}</p><pre>{code}</pre><p>x{separator}{_FENCE}</p></blockquote>"
        + _HISTORY_HTML["outlook"] + f"<pre>{code}</pre>"
    )
    for options in _THREAD_OPTIONS:
        for strip in (False, True):
            body = _converted_html(html_body, strip_quoted_headers=strip, strip_signatures=strip, **options)

            _assert_code_stays_code(body, _FENCE_PAYLOADS)


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\x85", "\x0b", "\x0c", "\x1c"])
def test_html_quoted_zone_text_line_separator_cannot_open_a_fence(separator: str) -> None:
    # Removing a leading "On ... wrote:" line re-split the zone with
    # splitlines(), so a fence run after the separator started a line and
    # paired with the pre's opening fence.
    html_body = (
        "<p>Reply.</p><p>On second thought, I wrote:</p>"
        f"<blockquote><p>On top of that I wrote:</p><p>x{separator}{_FENCE} y</p>"
        "<pre>&lt;img src=x onerror=alert(1)&gt;</pre><p>z</p></blockquote>"
    )
    for options in _THREAD_OPTIONS:
        body = _converted_html(html_body, strip_quoted_headers=True, **options)

        _assert_code_stays_code(body, _FENCE_PAYLOADS)
        assert f"x{separator}\\`\\`\\` y" in body or options["thread_mode"] == "latest"


def test_html_forward_and_inline_quote_rendering_keep_fences_paired() -> None:
    forward = (
        "<p>FYI</p>" + _HISTORY_HTML["forwarded"]
        + "<pre>From: Mallory\nDate: today\n&lt;img src=x onerror=alert(1)&gt;</pre><p>Body.</p>"
    )
    inline = (
        "<p>Answers below.</p>" + _HISTORY_HTML["on-wrote"]
        + "<blockquote><p>First question?</p><pre>&lt;script&gt;alert(2)&lt;/script&gt;\n&gt; still code</pre></blockquote>"
        + "<p>First answer.</p>"
        + "<blockquote><p>Second question?</p></blockquote><p>Second answer.</p>"
    )
    for html_body in (forward, inline):
        for options in _THREAD_OPTIONS:
            body = _converted_html(html_body, **options)

            _assert_code_stays_code(body, _FENCE_PAYLOADS)
    structured = _converted_html(forward, thread_mode="structured")
    assert "## Forwarded from Carol" in structured
    assert "From: Mallory\nDate: today\n<img src=x onerror=alert(1)>\n" in _code_texts(structured)



# An HTML body that is only one pre of text is a plain-text message in an
# HTML wrapper: it converts exactly as that text in a text/plain part would.
_PLAIN_LINES = [
    *_HOSTILE_TEXT,
    _FENCE, _FENCE + " python", "~~~", "  ~~~~ x", "    " + _FENCE, "> " + _FENCE,
    "> quoted", ">> deeper", ">", "> > spaced",
    "-- ", "Bob",
    "On Mon, Mar 2, 2026 at 9:00 AM Bob <bob@example.com> wrote:",
    "---------- Forwarded message ---------", "From: Bob <bob@example.com>", "Subject: Old",
    "-----Original Message-----", "Sent: Monday, March 2, 2026 9:00 AM", "To: Alice",
    "**From:** Bob", "# not a heading", "1. step", "  - detail", "",
    "a\u2028" + _FENCE, "b\u2029c", "d\x85" + _FENCE, "e\x0b" + _FENCE, _FENCE + "\x0c", "\x1c\x1d\x1e",
    " " + _FENCE, "　" + _FENCE, "trailing  ", "\tTabbed",
]


def _plain_and_pre_messages(text: str, tmp: str, wrap: str = "<html><body><pre>{}</pre></body></html>") -> tuple[Path, Path]:
    paths = []
    for name, subtype, content in (
        ("plain.eml", "plain", text),
        ("pre.eml", "html", wrap.format(_escaped(text))),
    ):
        msg = EmailMessage()
        msg["From"] = "alice@example.com"
        msg["To"] = "bob@example.com"
        msg["Subject"] = "Test"
        msg["Date"] = "Mon, 02 Mar 2026 10:00:00 +0000"
        msg.set_content(content, subtype=subtype)
        path = Path(tmp, name)
        path.write_bytes(bytes(msg))
        paths.append(path)
    return paths[0], paths[1]


def _body_of(path: Path, **options: object) -> str:
    result = convert(path, output=path.with_suffix(".md"), options=ConvertOptions(**options))
    assert result.success, result.error
    return Path(result.output).read_text(encoding="utf-8").split("\n---\n", 1)[1]


def _generated_plain_texts() -> list[str]:
    import random

    rng = random.Random(20261215)
    texts = ["\n".join(_PLAIN_LINES)]
    for _ in range(40):
        lines = [rng.choice(_PLAIN_LINES) for _ in range(rng.randint(1, 14))]
        if not "".join(lines).strip():
            lines.append("word")
        texts.append("\n".join(lines) + rng.choice(["", "\n"]))
    return texts


def test_html_body_of_one_pre_converts_as_its_text_in_a_plain_part() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        for text in _generated_plain_texts():
            plain, pre = _plain_and_pre_messages(text, tmp)
            for options in _THREAD_OPTIONS:
                for strip in (False, True):
                    extra = {"strip_signatures": strip, "strip_quoted_headers": strip, "strip_disclaimers": strip}
                    expected = _body_of(plain, **options, **extra)
                    assert _body_of(pre, **options, **extra) == expected, (text, options, strip)


@pytest.mark.parametrize(
    "wrap",
    [
        "<pre>{}</pre>",
        "<div><div><pre>{}</pre></div></div>",
        "<html><head></head><body>\n  <!-- note --><div>\n<pre>{}</pre>\n</div>\n</body></html>",
    ],
)
def test_html_body_of_one_pre_matches_plain_in_any_wrapper(wrap: str) -> None:
    text = "Please confirm.\n\nOn Monday, Mira <mira@example.test> wrote:\n> Earlier " + _FENCE + "\n> <b>x</b>"
    with tempfile.TemporaryDirectory() as tmp:
        plain, pre = _plain_and_pre_messages(text, tmp, wrap)
        for options in _THREAD_OPTIONS:
            body = _body_of(pre, **options)
            assert body == _body_of(plain, **options)
            assert _FENCE + "\n" not in body.split("Earlier", 1)[0]
            assert _live_markup(body) == []


def test_html_body_of_one_pre_line_ending_normalisation() -> None:
    # The HTML parser drops one newline right after <pre> and reads CR and
    # CRLF as LF; the plain part is compared with that text.
    raw = "\nfirst\r\nsecond\rthird\n\nOn Mon, Mar 2, 2026 at 9:00 AM Bob <bob@example.com> wrote:\n> old"
    text = raw[1:].replace("\r\n", "\n").replace("\r", "\n")
    with tempfile.TemporaryDirectory() as tmp:
        plain, _ = _plain_and_pre_messages(text, tmp)
        msg = EmailMessage()
        msg["From"] = "alice@example.com"
        msg["To"] = "bob@example.com"
        msg["Subject"] = "Test"
        msg["Date"] = "Mon, 02 Mar 2026 10:00:00 +0000"
        msg.set_content("<pre>" + _escaped(raw) + "</pre>", subtype="html", cte="base64")
        pre = Path(tmp, "crlf.eml")
        pre.write_bytes(bytes(msg))
        for options in _THREAD_OPTIONS:
            assert _body_of(pre, **options) == _body_of(plain, **options)


@pytest.mark.parametrize(
    "html_body",
    [
        "<p>Hi</p><pre>{}</pre>",
        "word<pre>{}</pre>",
        "<pre>{}</pre>after",
        "<pre>{}<b>bold</b></pre>",
        "<pre>{}<br>x</pre>",
        '<pre>{}<a href="https://example.com/">x</a></pre>',
        "<pre><code>{}</code></pre>",
        "<pre>{}</pre><pre>second</pre>",
        "<blockquote><pre>{}</pre></blockquote>",
        '<pre>{}</pre><img src="https://example.com/a.png" alt="a">',
        "<div><pre>{}</pre></div><div></div>",
        "<span><pre>{}</pre></span>",
    ],
)
def test_html_body_beside_or_inside_other_elements_keeps_the_fenced_block(html_body: str) -> None:
    code = _escaped("-----Original Message-----\nFrom: Bob\nSent: Monday, March 2, 2026 9:00 AM\n" + _FENCE_PAYLOADS[0])
    for options in _THREAD_OPTIONS:
        body = _converted_html(html_body.format(code), **options)

        _assert_code_stays_code(body, _FENCE_PAYLOADS[:1])
        assert _FENCE_PAYLOADS[0] in "".join(_code_texts(body))


@pytest.mark.parametrize(
    ("html_body", "expected"),
    [
        ("<pre>a &lt;b&gt;</pre>", "a <b>"),
        ("<html><head></head><body><div><pre>\nx\ny</pre></div>\n</body></html>", "x\ny"),
        ("<!-- c --><pre>a<!-- d -->b</pre>", "ab"),
        ("<pre> </pre>", None),
        ("<pre> </pre>", None),
        ("<pre></pre>", None),
        ("<p>x</p><pre>a</pre>", None),
        ("<pre>a</pre><pre>b</pre>", None),
        ("<pre>a<b>b</b></pre>", None),
        ("<pre>a</pre><div></div>", None),
        ("<pre>a</pre> ", None),
        ("<html><head><title>t</title></head><body><pre>a</pre></body></html>", None),
        ("<p>no pre</p>", None),
        ("", None),
    ],
)
def test_pre_only_text_recognises_only_a_lone_pre_of_text(html_body: str, expected: str | None) -> None:
    from dead_letter.core.html import pre_only_text
    from dead_letter.core.sanitize import sanitize_html

    assert pre_only_text(sanitize_html(html_body) if html_body else html_body) == expected


def test_html_body_of_one_pre_keeps_html_diagnostics_and_tag_stripping(tmp_path: Path) -> None:
    from dead_letter.core._pipeline import _build_rendered_markdown

    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "bob@example.com"
    msg["Subject"] = "Test"
    msg.set_content(
        '<div><pre>Reply \U000e0041\U000e0042here.\n\nOn Mon, Mar 2, 2026 at 9:00 AM Bob wrote:\n&gt; old</pre>'
        '<span style="display:none"></span></div>',
        subtype="html",
    )
    source = tmp_path / "message.eml"
    source.write_bytes(bytes(msg))

    result, _parsed, rendered, diagnostics = _build_rendered_markdown(
        source, ConvertOptions(thread_mode="structured")
    )

    assert result.success
    assert diagnostics is not None
    assert diagnostics["selected_body"] == "html"
    assert diagnostics["stripped_hidden_text"]["count"] == 1
    assert "\U000e0041" not in rendered.body
    assert rendered.body.startswith("Reply here.\n\n")
    assert _FENCE not in rendered.body


def test_attached_message_with_one_pre_body_converts_as_plain(tmp_path: Path) -> None:
    from dead_letter.core._pipeline import _build_rendered_markdown

    text = "Inner reply <b>x</b>\n\nOn Mon, Mar 2, 2026 at 9:00 AM Bob <bob@example.com> wrote:\n> old " + _FENCE
    inner = EmailMessage()
    inner["From"] = "Rita <rita@venue.example>"
    inner["To"] = "dana@northwind.example"
    inner["Subject"] = "Inner"
    inner["Date"] = "Mon, 02 Mar 2026 10:00:00 +0000"
    inner.set_content("<pre>" + _escaped(text) + "</pre>", subtype="html")
    plain_inner = EmailMessage()
    for name in ("From", "To", "Subject", "Date"):
        plain_inner[name] = inner[name]
    plain_inner.set_content(text)
    bodies = []
    for attached in (inner, plain_inner):
        outer = EmailMessage()
        outer["From"] = "Dana <dana@northwind.example>"
        outer["To"] = "legal@northwind.example"
        outer["Subject"] = "Fwd: inner"
        outer.set_content("See attached.\n")
        outer.add_attachment(attached)
        source = tmp_path / "outer.eml"
        source.write_bytes(bytes(outer))
        result, _parsed, rendered, _diagnostics = _build_rendered_markdown(source, ConvertOptions())
        assert result.success
        bodies.append(rendered.body)

    assert bodies[0] == bodies[1]
    assert "## Attached message from Rita" in bodies[0]
    assert _FENCE + "\n" not in bodies[0]


def test_long_single_pre_html_message_quotes_history_again(tmp_path: Path) -> None:
    text = (
        "Please secure the harp frame immediately and confirm it is stable. I will bring straps by noon.\n\n"
        "On Monday, Mira <mira@example.test> wrote:\n"
        + "".join(
            f"> Archive entry {index}: The wind harp ledger used pale paper. The shelf number was {index + 30}.\n"
            for index in range(70)
        )
    )
    message = EmailMessage()
    message["From"] = "Sender <sender@example.test>"
    message["To"] = "Recipient <recipient@example.test>"
    message["Subject"] = "Re: Harp frame"
    message["Date"] = "Tue, 03 Mar 2026 09:00:00 +0000"
    message.set_content(text)
    message.add_alternative(f"<html><body><pre>{html.escape(text)}</pre></body></html>", subtype="html")
    source = tmp_path / "wind-harp-long.eml"
    source.write_bytes(bytes(message))

    _result, _parsed, _rendered, diagnostics, threaded = _pipeline._build_pipeline_snapshot(
        source, ConvertOptions(dry_run=True, thread_mode=ThreadMode.STRUCTURED)
    )

    assert [zone.kind.value for zone in threaded.zones] == ["body", "quoted"]
    assert threaded.zones[0].content.startswith("Please secure the harp frame")
    assert sum(len(zone.content) for zone in threaded.zones if zone.kind is ZoneKind.QUOTED) > 5000
    assert all(zone.source_kind == "plain" for zone in threaded.zones)
    assert diagnostics is not None
    assert diagnostics["selected_body"] == "html"


# ---------------------------------------------------------------------------
# render_eml_to_markdown: the read-only counterpart of convert
# ---------------------------------------------------------------------------

_FIXTURES = Path(__file__).parent / "fixtures"
_VERBOSE = ConvertOptions(
    include_all_headers=True, include_raw_html=True, embed_inline_images=True, thread_mode=ThreadMode.STRUCTURED,
)


@pytest.fixture
def no_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("rendering must not touch the filesystem")

    for name in ("_resolve_output_target", "_open_collision_safe_output", "_require_unchanged_source"):
        monkeypatch.setattr(_pipeline, name, fail)
    for name in ("mkdir", "unlink"):
        monkeypatch.setattr(os, name, fail)


@pytest.mark.parametrize("name", sorted(path.name for path in _FIXTURES.glob("*.eml")))
def test_render_eml_to_markdown_matches_the_written_file(tmp_path: Path, name: str) -> None:
    for index, options in enumerate((None, _VERBOSE)):
        converted = convert(_FIXTURES / name, output=tmp_path / f"{index}.md", options=options)
        result, markdown = _pipeline.render_eml_to_markdown(_FIXTURES / name, options=options)

        assert result.success is converted.success is True
        assert converted.output is not None and markdown is not None
        assert markdown.encode("utf-8") == converted.output.read_bytes()
        assert result.output is None
        assert (result.subject, result.sender, result.date, result.attachments) == (
            converted.subject, converted.sender, converted.date, converted.attachments,
        )


def test_render_eml_to_markdown_writes_and_deletes_nothing(tmp_path: Path, no_writes: None) -> None:
    source = tmp_path / "mail.eml"
    source.write_bytes(b"From: a@example.com\nSubject: Kept\n\nHello\n")
    options = ConvertOptions(delete_eml=True)

    result, markdown = _pipeline.render_eml_to_markdown(source, options=options)

    assert result.success is True and result.output is None and result.subject == "Kept"
    assert markdown is not None and "Hello" in markdown
    assert options.delete_eml is True  # The caller's options are not changed.
    assert list(tmp_path.iterdir()) == [source]
    assert source.read_bytes().endswith(b"Hello\n")


@pytest.mark.parametrize("dry_run", [False, True])
def test_render_eml_to_markdown_missing_source_is_a_failed_result(tmp_path: Path, dry_run: bool) -> None:
    source = tmp_path / "missing.eml"
    options = ConvertOptions(dry_run=dry_run)

    result, markdown = _pipeline.render_eml_to_markdown(source, options=options)

    assert markdown is None
    assert result == convert(source, options=options)
    assert (result.success, result.sender, result.subject, result.dry_run) == (False, "unknown", "", dry_run)
    assert result.error == str(source.resolve())


def test_render_eml_to_markdown_rejects_another_suffix_like_convert(tmp_path: Path) -> None:
    source = tmp_path / "mail.txt"
    source.write_bytes(b"Subject: x\n\nbody\n")
    for function in (convert, _pipeline.render_eml_to_markdown):
        with pytest.raises(ValueError, match="Expected a .eml, .emlx or .msg file: "):
            function(source)


@pytest.mark.parametrize("kind", ["directory", "fifo"])
def test_render_eml_to_markdown_refuses_a_non_regular_file(tmp_path: Path, kind: str) -> None:
    source = tmp_path / "odd.eml"
    if kind == "directory":
        source.mkdir()
    elif hasattr(os, "mkfifo"):
        os.mkfifo(source)
    else:
        pytest.skip("needs os.mkfifo")

    result, markdown = _pipeline.render_eml_to_markdown(source)

    assert markdown is None
    assert result.success is False and result.error and result.error_code is None


def test_render_eml_to_markdown_reports_html_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_args: object, **_kwargs: object) -> tuple[object, str]:
        raise _pipeline.HtmlMarkdownFailure(
            "boom", plain_text_fallback_available=True, html_repair_available=False,
        )

    source = tmp_path / "mail.eml"
    source.write_bytes(b"Subject: x\n\nbody\n")
    monkeypatch.setattr(_pipeline, "_run_pipeline", fail)

    result, markdown = _pipeline.render_eml_to_markdown(source)

    assert markdown is None
    assert (result.success, result.error, result.error_code) == (False, "boom", "html_markdown_failed")
    assert (result.plain_text_fallback_available, result.html_repair_available) == (True, False)


def test_render_eml_to_markdown_fails_like_convert_on_text_utf8_cannot_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = _pipeline._run_pipeline
    monkeypatch.setattr(_pipeline, "_run_pipeline", lambda *args, **kwargs: (real(*args, **kwargs)[0], "lone \udc80 surrogate"))
    source = tmp_path / "mail.eml"
    source.write_bytes(b"Subject: x\n\nbody\n")

    result, markdown = _pipeline.render_eml_to_markdown(source)

    assert markdown is None
    assert result == convert(source, output=tmp_path / "out.md")
    assert result.success is False


def test_convert_with_markdown_matches_written_file_and_returns_none_on_failure(tmp_path: Path) -> None:
    target = tmp_path / "note.md"
    result, markdown = _pipeline.convert_with_markdown(_FIXTURES / "plain_text.eml", output=target)

    assert result.success is True
    assert result.output == target and markdown is not None
    assert markdown.encode("utf-8") == target.read_bytes()

    missing_result, missing_markdown = _pipeline.convert_with_markdown(tmp_path / "missing.eml", output=tmp_path)
    assert missing_result.success is False and missing_markdown is None

    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    blocked_result, blocked_markdown = _pipeline.convert_with_markdown(
        _FIXTURES / "plain_text.eml", output=blocker / "note.md"
    )
    assert blocked_result.success is False and blocked_markdown is None
