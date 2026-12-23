"""Issue #233 acceptance: positive evidence on the original HTML tree."""

import time
from email.message import EmailMessage
from pathlib import Path

import pytest

from dead_letter.core import convert
from dead_letter.core._html_parser import parse_html
from dead_letter.core.html_conversation import segment_html_conversation
from dead_letter.core.quotes import detect_quote_patterns
from dead_letter.core.types import ConvertOptions, ZoneKind

MARKER = "----- Forwarded Message -----"
BOB = "On Mon, Mar 2, 2026 at 9:00 AM Bob wrote:"
CAROL = "On Sun, Mar 1, 2026 at 9:00 AM Carol wrote:"
CLASSES = ["gmail_quote", "protonmail_quote", "yahoo_quoted"]


def _render(tmp_path, html, mode, *, strip_hidden_text=True):
    source = tmp_path / "synthetic.eml"
    output = tmp_path / "out.md"
    message = EmailMessage()
    message["From"] = "Sender <sender@example.com>"
    message["Subject"] = "Synthetic wrapper"
    message.set_content(html, subtype="html")
    source.write_bytes(bytes(message))
    result = convert(
        source,
        output=output,
        options=ConvertOptions(thread_mode=mode, strip_hidden_text=strip_hidden_text),
    )
    assert result.success, result.error
    assert result.output is not None
    _, meta, body = result.output.read_text().split("---\n", 2)
    return meta, body.strip()


def _best_of_result(run, repeats=2):
    samples = []
    for _ in range(repeats):
        started = time.perf_counter()
        result = run()
        samples.append((time.perf_counter() - started, result))
    elapsed, result = min(samples, key=lambda sample: sample[0])
    return result, elapsed


def _forward(payload="KEEP PAYLOAD."):
    return f'<div class="gmail_quote"><div class="gmail_attr"><b>{MARKER}</b><br>From: Bob<br>Date: Wed, Mar 4, 2026 at 9:00 AM<br>Subject: Report<br></div><div>{payload}</div></div>'


@pytest.mark.parametrize("mode", ["latest", "structured"])
@pytest.mark.parametrize("attrs", [
    'class="gmail_quote"',
    'class="protonmail_quote"',
    'class="yahoo_quoted"',
    'id="yahoo_quoted_123"',
    'class="x_gmail_quote"',
])
@pytest.mark.parametrize("quote_kind", ["wrapper", "unclassed-blockquote", "classed-blockquote"])
def test_extracted_quote_keeps_surrounding_words_separate(tmp_path, mode, attrs, quote_kind):
    if quote_kind == "classed-blockquote":
        html = f'<div {attrs}>See below<blockquote {attrs}>OLD HISTORY</blockquote>more text</div>'
    elif quote_kind == "unclassed-blockquote":
        html = f'<div {attrs}>See below<blockquote>OLD HISTORY</blockquote>more text</div>'
    else:
        html = f'See below<div {attrs}>{BOB}<br>OLD HISTORY</div>more text'

    meta, body = _render(tmp_path, html, mode)

    authored = body.split("\n\n## ", 1)[0]
    assert authored.split() == ["See", "below", "more", "text"]
    assert body.count("See below") == body.count("more text") == 1
    assert body.count("OLD HISTORY") == (1 if mode == "structured" else 0)
    if mode == "structured":
        assert "thread_messages: 1" in meta


@pytest.mark.parametrize("mode", ["latest", "structured"])
@pytest.mark.parametrize("cls", [*CLASSES, "front-blockquote"])
def test_bare_classed_quote_keeps_surrounding_words_separate(tmp_path, mode, cls):
    html = f'See below<blockquote class="{cls}">OLD HISTORY</blockquote>more text'

    meta, body = _render(tmp_path, html, mode)

    assert body.split("\n\n## ", 1)[0].split() == ["See", "below", "more", "text"]
    assert body.count("OLD HISTORY") == (1 if mode == "structured" else 0)
    if mode == "structured":
        assert "thread_messages: 1" in meta


@pytest.mark.parametrize("mode", ["latest", "structured"])
def test_outlook_split_keeps_following_inline_text_with_history(tmp_path, mode):
    html = 'See below<div id="divRplyFwdMsg">OLD HISTORY</div>more text'

    meta, body = _render(tmp_path, html, mode)

    assert body.split("\n\n## ", 1)[0] == "See below"
    if mode == "structured":
        assert "thread_messages: 1" in meta
        assert body.count("OLD HISTORY") == body.count("more text") == 1
        assert "OLD HISTORYmore text" not in body
    else:
        assert "OLD HISTORY" not in body and "more text" not in body


@pytest.mark.parametrize("mode", ["latest", "structured"])
def test_bare_unclassed_quote_keeps_its_existing_boundaries(tmp_path, mode):
    meta, body = _render(tmp_path, 'See below<blockquote>OLD HISTORY</blockquote>more text', mode)

    assert body == "See below\n\n> OLD HISTORY\n\nmore text"
    assert "thread_messages:" not in meta


@pytest.mark.parametrize("mode", ["latest", "structured"])
@pytest.mark.parametrize("tag", ["center", "details", "summary", "legend", "menu", "dialog"])
def test_stripped_block_tag_keeps_attribution_on_its_own_line(tmp_path, mode, tag):
    # A closed dialog is never shown, so its text would be removed.
    opening_tag = "dialog open" if tag == "dialog" else tag
    before = f"<{opening_tag}>Hi</{tag}>"
    attribution = f"<{opening_tag}>{BOB}</{tag}>"
    html = f'<div class="gmail_quote">{before}{attribution}<blockquote>OLD HISTORY</blockquote></div>'

    meta, body = _render(tmp_path, html, mode)

    assert body.split("\n\n## ", 1)[0] == "Hi"
    if mode == "structured":
        assert "thread_messages: 1" in meta
        assert body.count("## From Bob") == body.count("OLD HISTORY") == 1
    else:
        assert "Bob" not in body and "OLD HISTORY" not in body


@pytest.mark.parametrize("mode", ["latest", "structured"])
@pytest.mark.parametrize("html, expected", [
    ("<center>Newsletter paragraph.</center>", "Newsletter paragraph."),
    ("Before<center>Centered paragraph.</center>After", "Before\n\nCentered paragraph.\n\nAfter"),
    ("<details><summary>Summary</summary>Details</details>", "Summary\n\nDetails"),
    ("Before<details><summary>Summary</summary>Details</details>After", "Before\n\nSummary\n\nDetails\n\nAfter"),
])
def test_stripped_block_content_renders_clean_paragraphs(tmp_path, mode, html, expected):
    meta, body = _render(tmp_path, html, mode)

    assert body == expected
    assert "thread_messages:" not in meta


@pytest.mark.parametrize("mode", ["latest", "structured"])
@pytest.mark.parametrize("namespace", ["svg", "math"])
@pytest.mark.parametrize("tag", ["style", "script", "iframe", "xmp", "noembed", "noframes"])
def test_foreign_raw_text_stays_out_of_rendered_output(tmp_path, mode, namespace, tag):
    payload = (
        '&lt;img src="https://tracker.example/p.gif?u=victim"&gt;'
        '&lt;p&gt;&lt;a href="https://evil.example/login"&gt;Reset your password&lt;/a&gt;&lt;/p&gt;'
    )
    html = f'<p>Hello</p><!-- <center> --><{namespace}><{tag}>{payload}</{tag}></{namespace}>'

    _, body = _render(tmp_path, html, mode)

    assert body == "Hello"
    assert "tracker.example" not in body and "evil.example" not in body
    assert "![" not in body and "](" not in body


@pytest.mark.parametrize("mode", ["latest", "structured"])
@pytest.mark.parametrize("nested", [False, True])
def test_quote_extraction_preserves_preformatted_newlines(tmp_path, mode, nested):
    content = 'code\n<blockquote class="gmail_quote">OLD HISTORY</blockquote>more'
    if nested:
        content = f"<span>{content}</span>"

    _, body = _render(tmp_path, f"<pre>{content}</pre>", mode)

    assert body.split("\n\n## ", 1)[0] == "```\ncode\nmore\n```"
    assert body.count("OLD HISTORY") == (1 if mode == "structured" else 0)


@pytest.mark.parametrize("mode", ["latest", "structured"])
def test_quote_after_existing_break_does_not_add_blank_line(tmp_path, mode):
    html = f'Hi<div class="gmail_quote">Pre<br>{BOB}<br><blockquote>OLD HISTORY</blockquote>Post</div>'

    _, body = _render(tmp_path, html, mode)

    assert body.split("\n\n## ", 1)[0] == "Hi\n\nPre  \nPost"
    assert body.count("OLD HISTORY") == (1 if mode == "structured" else 0)


@pytest.mark.parametrize("mode", ["latest", "structured"])
def test_adjacent_quotes_leave_only_one_inline_boundary(tmp_path, mode):
    html = (
        'See below<blockquote class="gmail_quote">FIRST HISTORY</blockquote>'
        '<blockquote class="gmail_quote">SECOND HISTORY</blockquote>more'
    )

    _, body = _render(tmp_path, html, mode)

    assert body.split("\n\n## ", 1)[0] == "See below  \nmore"
    for history in ("FIRST HISTORY", "SECOND HISTORY"):
        assert body.count(history) == (1 if mode == "structured" else 0)


@pytest.mark.parametrize("mode", ["latest", "structured"])
@pytest.mark.parametrize("attributes", ['title="t"', 'lang="en"', 'title="t" lang="en"', "title lang"])
def test_center_with_generic_attributes_keeps_paragraph_boundaries(tmp_path, mode, attributes):
    html = f"Before<center {attributes}>Centered</center>After"

    _, body = _render(tmp_path, html, mode)

    assert body == "Before\n\nCentered\n\nAfter"


@pytest.mark.parametrize("mode", ["latest", "structured"])
@pytest.mark.parametrize("before, after", [
    ("Pre<b>", "</b>Post"),
    ("<span>Pre</span><span>", "</span><span>Post</span>"),
    ("Pre<b><span>", "</span></b>Post"),
    ("Pre<b> \n<span> \n", " \n</span> \n</b>Post"),
])
def test_quote_inside_inline_ancestors_keeps_outer_words_separate(tmp_path, mode, before, after):
    html = f'{before}<blockquote class="gmail_quote">OLD HISTORY</blockquote>{after}'

    _, body = _render(tmp_path, html, mode)

    authored = body.split("\n\n## ", 1)[0]
    assert authored.split() == ["Pre", "Post"]
    assert len(authored.splitlines()) == 2
    assert body.count("Pre") == body.count("Post") == 1
    assert body.count("OLD HISTORY") == (1 if mode == "structured" else 0)


@pytest.mark.parametrize("mode", ["latest", "structured"])
@pytest.mark.parametrize("before, after", [
    ("<span>Pre<br></span>", "Post"),
    ("Pre", "<span><br>Post</span>"),
    ("<span>Pre<em><br></em></span>", "Post"),
    ("Pre", "<span><em><br></em>Post</span>"),
    ("<span>Pre<br> \n<em></em></span>", "Post"),
    ("Pre", "<span><em></em> \n<br>Post</span>"),
])
def test_inline_neighbor_edge_break_does_not_add_blank_line(tmp_path, mode, before, after):
    html = f'{before}<blockquote class="gmail_quote">OLD HISTORY</blockquote>{after}'

    _, body = _render(tmp_path, html, mode)

    assert body.split("\n\n## ", 1)[0] == "Pre  \nPost"
    assert body.count("OLD HISTORY") == (1 if mode == "structured" else 0)


@pytest.mark.parametrize("mode", ["latest", "structured"])
@pytest.mark.parametrize("before, after", [
    ("See<br><span></span>", "more"),
    ("See", "<span></span><br>more"),
])
def test_empty_inline_sibling_does_not_hide_existing_break(tmp_path, mode, before, after):
    html = f'{before}<blockquote class="gmail_quote">OLD HISTORY</blockquote>{after}'

    _, body = _render(tmp_path, html, mode)

    assert body.split("\n\n## ", 1)[0] == "See  \nmore"
    assert body.count("OLD HISTORY") == (1 if mode == "structured" else 0)


@pytest.mark.parametrize("mode", ["latest", "structured"])
def test_r1_f1_body_wrapper_note_before_nested_forward(tmp_path, mode):
    html = (
        '<div>Hi</div><div class="gmail_quote"><div>KEEP THIS NOTE.</div>'
        + _forward("FORWARD PAYLOAD. " * 30)
        + "</div>"
    )
    meta, body = _render(tmp_path, html, mode)
    assert (
        body.index("Hi")
        < body.index("KEEP THIS NOTE.")
        < body.index("FORWARD PAYLOAD.")
    )
    if mode == "structured":
        assert "thread_messages: 1" in meta
        assert body.index("KEEP THIS NOTE.") < body.index("## Forwarded from Bob")
        assert "Earlier message" not in body


@pytest.mark.parametrize("mode", ["latest", "structured"])
@pytest.mark.parametrize("cls", CLASSES)
@pytest.mark.parametrize("interleaved", [False, True])
def test_r1_f2_and_case_j_independent_sibling_replies(tmp_path, mode, cls, interleaved):
    html = f'<div>Thanks.</div><div class="{cls}">{BOB}<br><blockquote>BOB HISTORY</blockquote></div><div>BETWEEN.</div><div class="{cls}">{CAROL}<br><blockquote>CAROL HISTORY</blockquote></div><div>AFTER.</div>'
    if not interleaved:
        html = html.replace("<div>BETWEEN.</div>", "").replace("<div>AFTER.</div>", "")
    meta, body = _render(tmp_path, html, mode)
    if interleaved:
        assert body.index("Thanks.") < body.index("BETWEEN.") < body.index("AFTER.")
    if mode == "latest":
        assert "HISTORY" not in body
        if not interleaved:
            assert body == "Thanks."
    else:
        assert "thread_messages: 2" in meta
        assert body.index("CAROL HISTORY") < body.index("BOB HISTORY")
        if interleaved:
            assert body.index("AFTER.") < body.index("CAROL HISTORY")


@pytest.mark.parametrize("mode", ["latest", "structured"])
@pytest.mark.parametrize("cls", ["protonmail_quote", "yahoo_quoted", "x_gmail_quote"])
def test_r2_f1_sibling_current_answer(tmp_path, mode, cls):
    answer = (
        "<div>My answer:</div><div>APPROVE THE ORDER.</div>"
        if cls != "x_gmail_quote"
        else "MY CURRENT ANSWER."
    )
    html = f'<div>Please see my answer below.</div><div class="{cls}">{BOB}<br><blockquote>OLD HISTORY</blockquote></div><div class="{cls}">{answer}</div>'
    meta, body = _render(tmp_path, html, mode)
    current = "APPROVE THE ORDER." if cls != "x_gmail_quote" else "MY CURRENT ANSWER."
    assert current in body
    if mode == "latest":
        assert "OLD HISTORY" not in body
    else:
        assert "thread_messages: 1" in meta
        assert (
            body.index(current) < body.index("## From Bob") < body.index("OLD HISTORY")
        )


@pytest.mark.parametrize("mode", ["latest", "structured"])
@pytest.mark.parametrize("cls", ["protonmail_quote", "yahoo_quoted"])
@pytest.mark.parametrize("count", [64, 65])
def test_r2_f3_no_first_line_scan_cap(tmp_path, mode, cls, count):
    html = (
        f'<div>FYI.</div><div class="{cls}">'
        + "<span></span>" * count
        + f'{MARKER}<br>From: Bob<br><br><blockquote class="gmail_quote">KEEP FORWARDED PAYLOAD.</blockquote></div>'
    )
    meta, body = _render(tmp_path, html, mode)
    assert "KEEP FORWARDED PAYLOAD." in body
    assert "Bob" in body
    assert "Earlier message" not in body
    if mode == "structured":
        assert "thread_messages: 1" in meta
        assert "## Forwarded from Bob" in body


@pytest.mark.parametrize("mode", ["latest", "structured"])
@pytest.mark.parametrize("cls", CLASSES)
@pytest.mark.parametrize("count", [0, 64, 65])
def test_r3_f1_bold_separator_all_18_combinations(tmp_path, mode, cls, count):
    html = (
        f'<div>FYI.</div><div class="{cls}">'
        + "<span></span>" * count
        + _forward()
        + "</div>"
    )
    meta, body = _render(tmp_path, html, mode)
    assert "KEEP PAYLOAD." in body and "Bob" in body and "Report" in body
    assert "Earlier message" not in body
    if mode == "structured":
        assert "thread_messages: 1" in meta
        assert body.index("## Forwarded from Bob") < body.index("KEEP PAYLOAD.")
    else:
        assert "From: Bob" in body and "Date:" in body and "Subject: Report" in body


@pytest.mark.parametrize("mode", ["latest", "structured"])
@pytest.mark.parametrize("cls", CLASSES)
def test_r4_f1_heading_is_not_attribution(tmp_path, mode, cls):
    html = (
        f'<div>Hi.</div><div class="{cls}"><div>My answer:</div>'
        + "KEEP CURRENT ANSWER. " * 20
        + "</div>"
    )
    meta, body = _render(tmp_path, html, mode)
    assert "My answer:" in body and body.count("KEEP CURRENT ANSWER.") == 20
    assert "thread_messages:" not in meta


@pytest.mark.parametrize("mode", ["latest", "structured"])
def test_r4_f2_attribution_in_nested_wrapper(tmp_path, mode):
    html = (
        f'<div>Thanks.</div><div class="gmail_quote"><div class="gmail_quote">{BOB}</div><div>'
        + "OLD HISTORY. " * 30
        + "</div></div>"
    )
    meta, body = _render(tmp_path, html, mode)
    if mode == "latest":
        assert body == "Thanks."
    else:
        assert "thread_messages: 1" in meta
        assert "## From Bob (Mon, Mar 2, 2026 at 9:00 AM)" in body
        assert body.count("OLD HISTORY.") == 30


@pytest.mark.parametrize("mode", ["latest", "structured"])
@pytest.mark.parametrize(
    "cls",
    [
        "gmail_quote",
        "x_gmail_quote",
        "x_x_gmail_quote",
        "protonmail_quote",
        "yahoo_quoted",
        "ydp123yahoo_quoted",
        "prefixyahoo_quotedsuffix",
    ],
)
def test_research_a_f_g_h_i_structural_reply(tmp_path, mode, cls):
    attr = (
        "x_x_gmail_attr"
        if cls.startswith("x_x_")
        else "x_gmail_attr"
        if cls.startswith("x_")
        else "gmail_attr"
    )
    html = f'<div>Thanks!</div><div class="{cls}"><div class="{attr}">{BOB}</div><blockquote>OLD HISTORY</blockquote><div>KEEP AFTER.</div></div>'
    meta, body = _render(tmp_path, html, mode)
    assert "Thanks!" in body and "KEEP AFTER." in body
    if mode == "latest":
        assert "OLD HISTORY" not in body
    else:
        assert "thread_messages: 1" in meta
        assert body.index("KEEP AFTER.") < body.index("## From Bob")


@pytest.mark.parametrize("mode", ["latest", "structured"])
def test_research_c_gogcli_descendant_separator(tmp_path, mode):
    meta, body = _render(
        tmp_path,
        '<div>FYI</div><div class="gmail_quote"><div>---------- Forwarded message ---------<br>From: Bob<br>Subject: Report<br><br>PAYLOAD</div></div>',
        mode,
    )
    assert "PAYLOAD" in body and "Bob" in body
    if mode == "structured":
        assert "thread_messages: 1" in meta and "## Forwarded from Bob" in body


@pytest.mark.parametrize("mode", ["latest", "structured"])
def test_research_d_nested_signature_wrappers_are_body(tmp_path, mode):
    meta, body = _render(
        tmp_path,
        '<div class="gmail_quote"><div class="gmail_quote"><div class="gmail_signature">CURRENT SIGNATURE</div></div></div>',
        mode,
    )
    assert body == "CURRENT SIGNATURE"
    assert "thread_messages:" not in meta


@pytest.mark.parametrize("mode", ["latest", "structured"])
def test_research_e_proton_container_note(tmp_path, mode):
    html = '<div class="protonmail_quote"><div>Note</div><div class="protonmail_quote">------- Forwarded Message -------<br>From: Bob<br><blockquote class="protonmail_quote" type="cite">PAYLOAD</blockquote></div></div>'
    meta, body = _render(tmp_path, html, mode)
    assert body.index("Note") < body.index("PAYLOAD")
    if mode == "structured":
        assert "thread_messages: 1" in meta
        assert body.index("Note") < body.index("## Forwarded from Bob")


@pytest.mark.parametrize("mode", ["latest", "structured"])
@pytest.mark.parametrize(
    "attrs",
    [
        'class="gmail_quote"',
        'class="protonmail_quote"',
        'class="yahoo_quoted"',
        'id="yahoo_quoted_123"',
        'class="gmail_quote_container"',
    ],
)
def test_research_h_k_no_signal_wrappers_are_body(tmp_path, mode, attrs):
    meta, body = _render(
        tmp_path,
        f"<div>Thanks!</div><div {attrs}>" + "UNATTRIBUTED TEXT. " * 100 + "</div>",
        mode,
    )
    assert body.startswith("Thanks!") and body.count("UNATTRIBUTED TEXT.") == 100
    assert "thread_messages:" not in meta


@pytest.mark.parametrize("mode", ["latest", "structured"])
@pytest.mark.parametrize(
    "name", ["proton_forward", "proton_reply", "yahoo_forward", "yahoo_reply"]
)
def test_research_h_i_synthetic_client_fixtures(tmp_path, mode, name):
    source = Path(__file__).parent / "fixtures" / f"{name}.eml"
    output = tmp_path / "fixture.md"
    result = convert(source, output=output, options=ConvertOptions(thread_mode=mode))
    assert result.success, result.error
    text = output.read_text()
    if "forward" in name:
        assert "FORWARDED BODY" in text
        if mode == "structured":
            assert "thread_messages: 1" in text and "## Forwarded from" in text
    elif mode == "latest":
        assert "QUOTED REPLY" not in text
    else:
        assert "QUOTED REPLY" in text and "thread_messages: 1" in text


@pytest.mark.parametrize("mode", ["latest", "structured"])
def test_mobile_gmail_reply(tmp_path, mode):
    html = '<div dir="auto">Reply</div><div dir="auto"><div class="gmail_quote gmail_quote_container" dir="auto"><div dir="ltr" class="gmail_attr">On Thu, Oct 22, 2026 at 11:51 Quinn &lt;q@example.com&gt; wrote:<br></div><blockquote class="gmail_quote" style="margin:0 0 0 .8ex;border-left:1px #ccc solid;padding-left:1ex"><div>HISTORY</div></blockquote></div></div>'
    meta, body = _render(tmp_path, html, mode)
    if mode == "latest":
        assert body == "Reply"
    else:
        assert "thread_messages: 1" in meta and "HISTORY" in body


@pytest.mark.parametrize("mode", ["latest", "structured"])
def test_mobile_gmail_forward_without_body(tmp_path, mode):
    html = '<div><div><div class="gmail_quote"><div dir="ltr" class="gmail_attr">---------- Forwarded message ---------<br>From: <strong class="gmail_sendername" dir="auto">Sender</strong> <span dir="auto">&lt;s@example.com&gt;</span><br>Date: Wed, Oct 21, 2026 at 21:37<br>Subject: Report<br>To: &lt;q@example.com&gt;<br></div><div>PAYLOAD</div></div></div></div>'
    meta, body = _render(tmp_path, html, mode)
    assert "PAYLOAD" in body
    if mode == "structured":
        assert "thread_messages: 1" in meta and "## Forwarded from Sender" in body


@pytest.mark.parametrize("mode", ["latest", "structured"])
def test_r9_owa_boundary_owns_prefixed_wrapper(tmp_path, mode):
    html = '<div>Current</div><div id="divRplyFwdMsg">From: Bob</div><div class="x_x_gmail_quote">HISTORY</div><div>MORE HISTORY</div>'
    _, body = _render(tmp_path, html, mode)
    if mode == "latest":
        assert body == "Current"
    else:
        assert "HISTORY" in body and "MORE HISTORY" in body


@pytest.mark.parametrize("mode", ["latest", "structured"])
def test_r10_reply_only_render_fallback_preserves_quoted_provenance(tmp_path, mode):
    html = (
        f'<div class="gmail_quote">{BOB}<br><blockquote>ONLY CONTENT</blockquote></div>'
    )
    zones = segment_html_conversation(html).zones
    assert any(
        zone.kind is ZoneKind.QUOTED and "ONLY CONTENT" in zone.content
        for zone in zones
    )
    assert all(
        not parse_html(zone.content).text(strip=True)
        for zone in zones
        if zone.kind is ZoneKind.BODY
    )
    meta, body = _render(tmp_path, html, mode)
    assert "ONLY CONTENT" in body and "Bob" in body
    assert "thread_messages:" not in meta


@pytest.mark.parametrize(
    "cls,hint",
    [
        ("x_x_gmail_quote", "gmail"),
        ("protonmail_quote", "proton"),
        ("ydpABCyahoo_quoted", "yahoo"),
    ],
)
def test_new_quote_pattern_classes(cls, hint):
    assert hint in detect_quote_patterns(f'<div class="{cls}">Body</div>')


def test_yahoo_id_quote_pattern():
    assert "yahoo" in detect_quote_patterns('<div id="yahoo_quoted_1">Body</div>')


@pytest.mark.parametrize("count", [1000, 2000, 4000])
def test_r1_f3_deep_no_signal_wrappers(count):
    result = segment_html_conversation(
        '<div class="gmail_quote">' * count + "PAYLOAD" + "</div>" * count
    )
    assert len(result.zones) == 1 and result.zones[0].kind is ZoneKind.BODY
    assert result.zones[0].content == "<body>PAYLOAD</body>"


@pytest.mark.parametrize("count", [8000, 16000, 32000])
def test_r1_f4_long_leading_br_run(count):
    html = (
        '<div>Note.</div><div class="yahoo_quoted">'
        + " <br>" * count
        + f"{MARKER}<br>From: Bob<br><br>PAYLOAD</div>"
    )
    result = segment_html_conversation(html)
    assert [z.kind for z in result.zones] == [ZoneKind.BODY, ZoneKind.FORWARDED_BODY]
    assert "PAYLOAD" in result.zones[1].content


@pytest.mark.parametrize("cls", ["yahoo_quoted", "protonmail_quote"])
def test_r3_perf_deep_wrappers_long_br_run(cls):
    html = (
        "<div>Note.</div>"
        + f'<div class="{cls}">' * 60
        + " <br>" * 32000
        + f"{MARKER}<br>From: Bob<br><br>PAYLOAD"
        + "</div>" * 60
    )
    result = segment_html_conversation(html)
    assert [z.kind for z in result.zones] == [ZoneKind.BODY, ZoneKind.FORWARDED_BODY]
    assert result.zones[1].content.count("PAYLOAD") == 1


@pytest.mark.parametrize("cls", ["yahoo_quoted", "protonmail_quote"])
@pytest.mark.parametrize("count", [1000, 2000, 4000, 8000])
def test_r4_f3_whitespace_only_nested_wrappers(cls, count):
    html = (
        "<div>Note.</div>"
        + f'<div class="{cls}">' * count
        + (" " * 40 + "</div>") * count
        + "<div>END.</div>"
    )
    result = segment_html_conversation(html)
    assert len(result.zones) == 1
    assert "Note." in result.zones[0].content and "END." in result.zones[0].content


@pytest.mark.parametrize("mode", ["latest", "structured"])
@pytest.mark.parametrize("attrs", ['class="gmail_quote"', 'id="yahoo_quoted_123"'])
def test_structural_reply_keeps_other_wrapper_text(tmp_path, mode, attrs):
    html = (
        f"<div {attrs}><div>CURRENT BEFORE</div>"
        f'<div class="gmail_attr">{BOB}</div>'
        '<blockquote class="arbitrary-class">OLD HISTORY</blockquote>'
        "<div>CURRENT AFTER</div></div>"
    )
    meta, body = _render(tmp_path, html, mode)
    assert body.index("CURRENT BEFORE") < body.index("CURRENT AFTER")
    if mode == "latest":
        assert "OLD HISTORY" not in body and "Bob" not in body
    else:
        assert "thread_messages: 1" in meta
        assert body.index("CURRENT AFTER") < body.index("## From Bob")


@pytest.mark.parametrize("mode", ["latest", "structured"])
def test_yahoo_id_forward(tmp_path, mode):
    html = f'<div>FYI.</div><div id="yahoo_quoted_123">{MARKER}<br>From: Bob<br><br>PAYLOAD</div>'
    meta, body = _render(tmp_path, html, mode)
    assert "PAYLOAD" in body
    if mode == "structured":
        assert "thread_messages: 1" in meta and "## Forwarded from Bob" in body


@pytest.mark.parametrize(
    "marker", ["**----- Forwarded Message -----**", "__----- Forwarded Message -----__"]
)
def test_emphasized_separator_projection(marker):
    from dead_letter.core.forwarding import split_forward_marker

    assert split_forward_marker(marker + "\nFrom: Bob\nPAYLOAD") == (
        marker,
        "From: Bob\nPAYLOAD",
    )


# Cross-model review regressions, T233 r3. These precede the repair.
def _zone_text(zones, kind):
    return "\n".join(
        parse_html(zone.content).text(separator=" ", strip=True)
        for zone in zones
        if zone.kind is kind
    )


def test_r3_p1_1_approval_before_adjacent_attribution(tmp_path):
    html = f'<div class="gmail_quote">APPROVED, ship it today.<br>{BOB}<br><blockquote>OLD HISTORY</blockquote></div>'
    zones = segment_html_conversation(html).zones
    assert "APPROVED, ship it today." in _zone_text(zones, ZoneKind.BODY)
    assert BOB in _zone_text(zones, ZoneKind.QUOTED)
    assert "APPROVED" not in _zone_text(zones, ZoneKind.QUOTED)
    assert "APPROVED, ship it today." in _render(tmp_path, html, "latest")[1]


def test_r3_p1_1_single_block_attribution_preserves_before_after(tmp_path):
    html = f'<div class="gmail_quote"><div>CURRENT BEFORE</div><div>{BOB}</div><blockquote>OLD HISTORY</blockquote><div>CURRENT AFTER</div></div>'
    zones = segment_html_conversation(html).zones
    assert "CURRENT BEFORE" in _zone_text(zones, ZoneKind.BODY)
    assert "CURRENT AFTER" in _zone_text(zones, ZoneKind.BODY)
    assert BOB in _zone_text(zones, ZoneKind.QUOTED)
    assert "CURRENT" not in _zone_text(zones, ZoneKind.QUOTED)
    latest = _render(tmp_path, html, "latest")[1]
    assert "CURRENT BEFORE" in latest and "CURRENT AFTER" in latest
    assert "Bob" not in latest


@pytest.mark.parametrize("quote", ['<img src="cid:a" alt="">', ""])
def test_r3_p1_1_empty_quote_never_takes_following_answer(tmp_path, quote):
    html = f'<div>Hi</div><div class="gmail_quote"><blockquote class="gmail_quote">{quote}</blockquote>MY ANSWER AFTER<br>more</div>'
    zones = segment_html_conversation(html).zones
    assert "MY ANSWER AFTER" in _zone_text(zones, ZoneKind.BODY)
    assert "more" in _zone_text(zones, ZoneKind.BODY)
    assert "MY ANSWER AFTER" not in _zone_text(zones, ZoneKind.QUOTED)
    assert any(zone.kind is ZoneKind.QUOTED for zone in zones)
    latest = _render(tmp_path, html, "latest")[1]
    assert "MY ANSWER AFTER" in latest and "more" in latest


def test_r3_p1_1_proton_note_is_authored(tmp_path):
    html = '<div class="protonmail_quote"><div>Yes, approved.</div><blockquote class="protonmail_quote">OLD</blockquote></div>'
    zones = segment_html_conversation(html).zones
    assert "Yes, approved." in _zone_text(zones, ZoneKind.BODY)
    assert _zone_text(zones, ZoneKind.QUOTED) == "OLD"
    assert _render(tmp_path, html, "latest")[1] == "Yes, approved."


def test_r3_p1_1_nested_attribution_stays_with_its_owner(tmp_path):
    html = f'<div>CURRENT</div><div class="gmail_quote"><div class="gmail_quote">{BOB}<br>OLD BOB</div><blockquote>OLDER</blockquote></div>'
    zones = segment_html_conversation(html).zones
    quoted = "".join(z.content for z in zones if z.kind is ZoneKind.QUOTED)
    tree = parse_html(quoted)
    # The innermost wrapper containing OLD BOB retains its own attribution.
    matches = [node for node in tree.css("div.gmail_quote") if "OLD BOB" in node.text()]
    bob = matches[-1]
    assert BOB in bob.text()
    assert quoted.count(BOB) == 1
    assert "CURRENT" in _zone_text(zones, ZoneKind.BODY)
    assert _render(tmp_path, html, "latest")[1] == "CURRENT"


def test_r3_p1_2_shared_line_does_not_amplify_history():
    n, length = 50, 2000
    html = (
        '<div class="gmail_quote">' * n
        + "Z" * length
        + "<br>"
        + "<blockquote>b</blockquote></div>" * n
    )
    zones = segment_html_conversation(html).zones
    quoted_size = sum(len(z.content) for z in zones if z.kind is ZoneKind.QUOTED)
    assert quoted_size <= len(html) + 64 * n
    assert _zone_text(zones, ZoneKind.BODY).count("Z") == length


def test_r3_p1_4_reply_after_forward_cap(monkeypatch):
    from dead_letter.core import html_conversation as module

    monkeypatch.setattr(module, "_MAX_FORWARD_BLOCKS", 2)
    forward = f'<div><div class="gmail_quote"><div class="gmail_attr">{MARKER}<br>From: Bob<br></div>FWD</div></div>'
    reply = f'<div><div class="gmail_quote"><div class="gmail_attr">{BOB}</div><blockquote>OLDREPLY</blockquote></div></div>'
    zones = segment_html_conversation(
        "<div>NOTE</div>" + forward * 2 + reply + "<div>TRAILING BODY</div>"
    ).zones
    assert "OLDREPLY" in _zone_text(zones, ZoneKind.QUOTED)
    assert "OLDREPLY" not in _zone_text(zones, ZoneKind.BODY)
    assert "TRAILING BODY" in _zone_text(zones, ZoneKind.BODY)


@pytest.mark.parametrize("cls", CLASSES)
def test_r3_p2_1_bare_classed_blockquote_is_history(tmp_path, cls):
    html = f'<div>Reply</div><blockquote class="{cls}">old quoted history line</blockquote>'
    zones = segment_html_conversation(html).zones
    assert _zone_text(zones, ZoneKind.BODY) == "Reply"
    assert _zone_text(zones, ZoneKind.QUOTED) == "old quoted history line"
    assert "<blockquote" in next(z.content for z in zones if z.kind is ZoneKind.QUOTED)
    assert _render(tmp_path, html, "latest")[1] == "Reply"


def test_r3_p2_2_gmail_attr_accepts_unlisted_dashed_label():
    html = '<div>FYI</div><div class="gmail_quote gmail_quote_container"><div dir="ltr" class="gmail_attr">---------- 전달된 메일 ---------<br>보낸사람: Bob &lt;b@x&gt;<br>Date: 2026년 3월 2일<br>Subject: Report<br></div><div>FORWARDED PAYLOAD</div></div>'
    result = segment_html_conversation(html)
    assert "gmail_forward" in result.rules_triggered
    assert "FORWARDED PAYLOAD" in _zone_text(result.zones, ZoneKind.FORWARDED_BODY)


@pytest.mark.parametrize(
    "blank", ["\u200b", "\u200c", "\u200d", "\u2060", "\ufeff", "\u00ad"]
)
def test_r3_p2_3_format_only_first_line_is_blank(blank):
    html = f'<div>Top</div><div class="gmail_quote">{blank}<br>{BOB}<br>OLD</div>'
    zones = segment_html_conversation(html).zones
    assert "OLD" in _zone_text(zones, ZoneKind.QUOTED)
    assert "OLD" not in _zone_text(zones, ZoneKind.BODY)


def test_r3_p2_3_gmail_attr_wrapped_attribution():
    html = '<div>Top</div><div class="gmail_quote"><div class="gmail_attr">On Mon, Mar 2, 2026 at 9:00 AM Bob &lt;a@x&gt;<br>wrote:<br></div>OLD</div>'
    zones = segment_html_conversation(html).zones
    assert "OLD" in _zone_text(zones, ZoneKind.QUOTED)
    assert "OLD" not in _zone_text(zones, ZoneKind.BODY)


def test_r3_t1_deep_structural_reply_extraction():
    html = (
        "<div>LATEST</div>"
        + "<div>" * 2000
        + f'<div class="gmail_quote">{BOB}<br><blockquote>HISTORY</blockquote></div>'
        + "</div>" * 2000
    )
    zones, elapsed = _best_of_result(lambda: segment_html_conversation(html).zones)
    assert "HISTORY" in _zone_text(zones, ZoneKind.QUOTED)
    assert "HISTORY" not in _zone_text(zones, ZoneKind.BODY)
    assert elapsed < 2


@pytest.mark.parametrize(
    "prefix",
    [
        f"KEEP BEFORE<br><b>{BOB}</b><br>",
        f"<div>KEEP BEFORE<br>{BOB}<br></div>",
    ],
)
def test_r3_adjacent_inline_or_last_block_line_keeps_earlier_text(tmp_path, prefix):
    html = (
        f'<div class="gmail_quote">{prefix}<blockquote>OLD</blockquote>KEEP AFTER</div>'
    )
    zones = segment_html_conversation(html).zones
    assert "KEEP BEFORE" in _zone_text(zones, ZoneKind.BODY)
    assert "KEEP AFTER" in _zone_text(zones, ZoneKind.BODY)
    assert BOB in _zone_text(zones, ZoneKind.QUOTED)
    assert "KEEP" not in _zone_text(zones, ZoneKind.QUOTED)
    latest = _render(tmp_path, html, "latest")[1]
    assert "KEEP BEFORE" in latest and "KEEP AFTER" in latest


def test_r3_later_direct_quotes_are_history_between_text_stays_authored():
    # #241: talon, quotequail and Proton quote these; interleaved text stays.
    html = f'<div>TOP</div><div class="gmail_quote">{BOB}<br><blockquote>OLD</blockquote><div>CURRENT AFTER</div><blockquote>UNCLASSIFIED AFTER</blockquote><div>TAIL</div></div>'
    zones = segment_html_conversation(html).zones
    body = _zone_text(zones, ZoneKind.BODY)
    quoted = _zone_text(zones, ZoneKind.QUOTED)
    assert "UNCLASSIFIED AFTER" in quoted and "UNCLASSIFIED AFTER" not in body
    assert "CURRENT AFTER" in body and "TAIL" in body
    assert "CURRENT AFTER" not in quoted and "TAIL" not in quoted
    assert quoted.index("OLD") < quoted.index("UNCLASSIFIED AFTER")


def test_r3_bare_blockquote_takes_one_parent_attribution():
    html = f'<div>CURRENT</div>{BOB}<br><blockquote class="gmail_quote">OLD</blockquote><div>AFTER</div>'
    zones = segment_html_conversation(html).zones
    assert "Bob" not in _zone_text(zones, ZoneKind.BODY)
    assert BOB in _zone_text(zones, ZoneKind.QUOTED)
    assert "AFTER" in _zone_text(zones, ZoneKind.BODY)


def test_r3_empty_quote_is_an_attribution_boundary():
    html = f'<div>CURRENT</div><div class="gmail_quote">{BOB}<br><blockquote></blockquote><blockquote class="gmail_quote">OLD</blockquote></div>'
    zones = segment_html_conversation(html).zones
    assert sum(z.content.count(BOB) for z in zones) == 1


@pytest.mark.parametrize(
    "history",
    [
        '<div id="divRplyFwdMsg">OLD HISTORY</div>',
        '<blockquote class="front-blockquote">OLD HISTORY</blockquote>',
    ],
)
def test_r3_outlook_front_after_cap_remain_history(monkeypatch, history):
    from dead_letter.core import html_conversation as module

    monkeypatch.setattr(module, "_MAX_FORWARD_BLOCKS", 1)
    zones = segment_html_conversation(
        "<div>NOTE</div><div>" + _forward() + "</div>" + history
    ).zones
    assert "OLD HISTORY" in _zone_text(zones, ZoneKind.QUOTED)
    assert "OLD HISTORY" not in _zone_text(zones, ZoneKind.BODY)


def test_r3_forwards_past_cap_stay_body_without_taking_history(monkeypatch):
    from dead_letter.core import html_conversation as module

    monkeypatch.setattr(module, "_MAX_FORWARD_BLOCKS", 1)
    html = (
        "<div>NOTE</div>"
        + _forward("FIRST")
        + _forward("EXCESS")
        + f'<div class="gmail_quote">{BOB}<br><blockquote>HISTORY</blockquote></div><div>AFTER</div>'
    )
    zones = segment_html_conversation(html).zones
    assert "FIRST" in _zone_text(zones, ZoneKind.FORWARDED_BODY)
    assert "EXCESS" in _zone_text(zones, ZoneKind.BODY)
    assert "HISTORY" in _zone_text(zones, ZoneKind.QUOTED)
    assert "AFTER" in _zone_text(zones, ZoneKind.BODY)


def test_r3_unlisted_dashed_label_outside_gmail_attr_is_body():
    html = '<div>FYI</div><div class="gmail_quote">---------- 전달된 메일 ---------<br>From: Bob<br>PAYLOAD</div>'
    assert [z.kind for z in segment_html_conversation(html).zones] == [ZoneKind.BODY]


def test_r4_n1_long_dashed_nonseparator_is_bounded():
    html = '<div class="gmail_quote"><div class="gmail_attr">' + '-' * 5000 + 'x</div><blockquote>q</blockquote></div>'
    result, elapsed = _best_of_result(lambda: segment_html_conversation(html), repeats=3)
    assert elapsed < 0.1
    assert not any(z.kind is ZoneKind.FORWARDED_BODY for z in result.zones)


def test_r4_n1_empty_dashed_label_is_not_forward():
    html = '<div>TOP</div><div class="gmail_quote"><div class="gmail_attr">-----</div>BODY</div>'
    assert [z.kind for z in segment_html_conversation(html).zones] == [ZoneKind.BODY]


def test_r4_n2_nested_attrs_are_bounded():
    html = ('<div class="gmail_quote"><div class="gmail_attr">t<br>') * 2000 + 'x:' + '</div></div>' * 2000
    _, elapsed = _best_of_result(lambda: segment_html_conversation(html))
    assert elapsed < 1


def test_r4_n2_attr_fallback_uses_only_own_first_two_lines():
    html = '<div>TOP</div><div class="gmail_quote"><div class="gmail_attr">On Mon, Mar 2, 2026<br>at 9:00 AM Bob<br>wrote:</div>BODY</div>'
    assert [z.kind for z in segment_html_conversation(html).zones] == [ZoneKind.BODY]


def test_r4_n3_german_without_colon_is_bounded(tmp_path):
    html = '<div class="gmail_quote">Am ' + 'schrieb ' * 16000 + 'x<br>old</div>'
    _, elapsed = _best_of_result(lambda: segment_html_conversation(html))
    assert elapsed < 0.1
    assert 'old' in _render(tmp_path, html, 'latest')[1]


@pytest.mark.parametrize('history', [
    f'<div class="gmail_quote"><div class="gmail_attr">{BOB}</div><blockquote class="gmail_quote">HIST</blockquote></div>',
    '<blockquote class="gmail_quote">HIST</blockquote>',
    '<div id="divRplyFwdMsg">From: X<br>Sent: Y</div><div>HIST</div>',
    '<blockquote class="front-blockquote">HIST</blockquote>',
])
def test_r4_n4_history_inside_excess_forward_is_quoted(monkeypatch, history):
    from dead_letter.core import html_conversation as module

    monkeypatch.setattr(module, '_MAX_FORWARD_BLOCKS', 1, raising=False)
    excess = f'<div class="gmail_quote"><div class="gmail_attr">{MARKER}<br>From: A</div>EXCESS{history}</div>'
    zones = segment_html_conversation('<div>NOTE</div>' + _forward('FIRST') + excess).zones
    assert 'HIST' in _zone_text(zones, ZoneKind.QUOTED)
    assert 'HIST' not in _zone_text(zones, ZoneKind.BODY)
    assert 'EXCESS' in _zone_text(zones, ZoneKind.BODY)


def test_r4_n5_attribution_links_move_with_history(tmp_path):
    html = '<div>Thanks, sounds good.</div><div class="gmail_quote">On Mon, Mar 2, 2026 at 9:00 AM <a href="https://evil.example/track?id=1">Bob Smith</a> &lt;<a href="mailto:bob@x.com">bob@x.com</a>&gt; wrote:<br><blockquote class="gmail_quote">OLDQ</blockquote></div>'
    zones = segment_html_conversation(html).zones
    body = ''.join(z.content for z in zones if z.kind is ZoneKind.BODY)
    quoted = ''.join(z.content for z in zones if z.kind is ZoneKind.QUOTED)
    assert '<a' not in body
    assert 'https://evil.example/track?id=1' in quoted
    assert 'mailto:bob@x.com' in quoted
    latest = _render(tmp_path, html, 'latest')[1]
    assert 'evil.example' not in latest and 'mailto:' not in latest


def test_r4_n9_attribution_original_characters_are_preserved(tmp_path):
    html = '<div>TOP</div><div class="gmail_quote">On Mon, Mar 2, 2026 at 9:00 AM Ste\u00adphen 👩\u200d💻 &lt;s@x&gt; wrote:<br><blockquote>QQ</blockquote></div>'
    # With hidden-text stripping off, soft hyphen and ZWJ emoji both survive verbatim.
    structured_raw = _render(tmp_path, html, 'structured', strip_hidden_text=False)[1]
    heading_raw = next(line for line in structured_raw.splitlines() if line.startswith('## '))
    assert heading_raw == '## From Ste\u00adphen 👩\u200d💻 <s@x> (Mon, Mar 2, 2026 at 9:00 AM)'
    # With default hidden-text stripping on (#389), U+00AD soft hyphen is stripped while ZWJ emoji stays intact.
    structured = _render(tmp_path, html, 'structured')[1]
    heading = next(line for line in structured.splitlines() if line.startswith('## '))
    assert heading == '## From Stephen 👩\u200d💻 <s@x> (Mon, Mar 2, 2026 at 9:00 AM)'


@pytest.mark.parametrize('cls', ['gmail_quote', 'yahoo_quoted'])
def test_r4_n8_whole_wrapper_is_not_doubled(cls):
    html = f'<div>TOP</div><div class="{cls}">{BOB}<br>OLD</div>'
    zones = segment_html_conversation(html).zones
    quoted = ''.join(z.content for z in zones if z.kind is ZoneKind.QUOTED)
    assert len(parse_html(quoted).css(f'div.{cls}')) == 1


def test_r4_n10_nested_reply_sections_keep_main_order(tmp_path):
    html = f'<div>TOP</div><div class="gmail_quote"><div class="gmail_quote">{BOB}<br><blockquote>BOBQ</blockquote></div>{CAROL}<br><blockquote>CAROLQ</blockquote></div>'
    body = _render(tmp_path, html, 'structured')[1]
    assert body.index('## From Carol') < body.index('## From Bob')


def test_r4_co1_proton_dashed_line_joins_attribution():
    html = f'<div>TOP</div><div class="protonmail_quote">------- Original Message -------<br>{BOB}<br><br><blockquote class="protonmail_quote">OLD</blockquote></div>'
    zones = segment_html_conversation(html).zones
    body = _zone_text(zones, ZoneKind.BODY)
    quoted = _zone_text(zones, ZoneKind.QUOTED)
    assert 'Original Message' not in body and 'wrote:' not in body
    assert '------- Original Message -------' in quoted and BOB in quoted and 'OLD' in quoted


def test_r4_co2_authored_colon_leadin_stays_body(tmp_path):
    html = '<div>Hi Bob,</div><div>Here are my notes:</div><blockquote class="gmail_quote">QQ</blockquote>'
    zones = segment_html_conversation(html).zones
    assert 'Here are my notes:' in _zone_text(zones, ZoneKind.BODY)
    assert 'Here are my notes:' not in _zone_text(zones, ZoneKind.QUOTED)
    latest = _render(tmp_path, html, 'latest')[1]
    assert 'Hi Bob,' in latest and 'Here are my notes:' in latest


@pytest.mark.parametrize('html, authored', [
    (f'<div>Reply here<span><br></span>{BOB}<br><blockquote class="gmail_quote">QQ</blockquote></div>', 'Reply here'),
    (f'<div>Sounds good.<br><br><span>--<br>Jane Doe<br>Acme Inc.<br><br></span>{BOB}<br><blockquote class="gmail_quote">QQ</blockquote></div>', 'Jane Doe'),
    (f'<div>TOP<span>{_forward()}</span>{BOB}<br><blockquote class="gmail_quote">QQ</blockquote></div>', 'TOP'),
    (f'<div class="protonmail_quote"><span>AUTHX<br>------- Original Message -------</span><br>{BOB}<br><blockquote class="protonmail_quote">QQ</blockquote></div>', 'AUTHX'),
], ids=['span-br', 'span-signature', 'span-forward', 'proton-span-label'])
def test_r5_inline_sibling_holding_other_lines_stays_authored(tmp_path, html, authored):
    zones = segment_html_conversation(html).zones
    body = _zone_text(zones, ZoneKind.BODY)
    quoted = _zone_text(zones, ZoneKind.QUOTED)
    assert authored in body and authored not in quoted
    assert 'QQ' in quoted and 'wrote:' not in body
    assert authored in _render(tmp_path, html, 'latest')[1]


def test_r5_attribution_sharing_an_inline_element_with_a_later_line_stays_body():
    html = f'<div>TOP</div><div class="gmail_quote"><span>{BOB}<br>AUTH</span><blockquote>QQ</blockquote></div>'
    zones = segment_html_conversation(html).zones
    body = _zone_text(zones, ZoneKind.BODY)
    assert 'AUTH' in body and BOB in body
    assert _zone_text(zones, ZoneKind.QUOTED).strip() == 'QQ'


@pytest.mark.parametrize('html', [
    '<div class="gmail_quote">Am ' + 'schrieb ' * 16000 + 'x：<br>old</div>',
    '<div>TOP</div><div class="gmail_quote">On Mar 5, 2026, at 10:23 AM, ' + '&lt;' * 60000 + ':<br><blockquote>QQ</blockquote></div>',
    '<div>TOP</div><div>On Mar 5, 2026, at 10:23 AM, ' + '&lt;' * 60000 + ':</div><blockquote class="gmail_quote">QQ</blockquote>',
], ids=['fullwidth-german', 'lt-flood-wrapper', 'lt-flood-bare-blockquote'])
def test_r5_long_colon_lines_never_reach_the_attribution_parsers(html):
    zones, elapsed = _best_of_result(lambda: segment_html_conversation(html).zones)
    assert elapsed < 0.1
    assert 'schrieb' in _zone_text(zones, ZoneKind.BODY) or 'QQ' in _zone_text(zones, ZoneKind.QUOTED)


@pytest.mark.parametrize('inner', ['<img src="cid:x">', 'INNER'], ids=['image', 'text'])
def test_r5_block_holding_planned_history_is_not_taken_twice(inner):
    html = f'<div><div>{BOB}<blockquote class="gmail_quote">{inner}</blockquote></div><blockquote class="gmail_quote">QQ</blockquote></div>'
    zones = segment_html_conversation(html).zones
    quoted = _zone_text(zones, ZoneKind.QUOTED)
    assert quoted.count(BOB) == 1 and quoted.count('QQ') == 1
    assert quoted.count('INNER') == (1 if inner == 'INNER' else 0)
    assert 'wrote:' not in _zone_text(zones, ZoneKind.BODY)


def test_r5_dash_and_space_only_lines_are_not_labels():
    html = '<div class="gmail_quote"><div class="gmail_attr">-- -- --<br>From: A</div>PAYLOAD</div>'
    result = segment_html_conversation(html)
    assert result.rules_triggered == []
    assert 'PAYLOAD' in _zone_text(result.zones, ZoneKind.BODY)


@pytest.mark.parametrize('leading', ['<img src="cid:avatar" alt="Bob avatar">', '<a href="mailto:bob@x.com"><img src="cid:avatar"></a>', '<span></span>'], ids=['image', 'linked-image', 'empty-span'])
def test_r5_text_free_inline_siblings_stay_with_the_attribution(leading):
    html = f'{leading}{BOB}<br><blockquote class="gmail_quote">QQ</blockquote>'
    zones = segment_html_conversation(html).zones
    assert _zone_text(zones, ZoneKind.BODY).strip() == ''
    quoted = ''.join(z.content for z in zones if z.kind is ZoneKind.QUOTED)
    assert BOB in quoted and 'QQ' in quoted and leading.split()[0] in quoted


@pytest.mark.parametrize('inner', ['<img src="cid:x">', 'INNER'], ids=['image', 'text'])
def test_r5_gmail_attr_holding_planned_history_is_not_taken_whole(inner):
    html = f'<div><div class="gmail_attr">{BOB}<blockquote class="gmail_quote">{inner}</blockquote></div><blockquote class="gmail_quote">QQ</blockquote></div>'
    zones = segment_html_conversation(html).zones
    quoted = _zone_text(zones, ZoneKind.QUOTED)
    assert quoted.count(BOB) == 1 and quoted.count('QQ') == 1
    assert quoted.count('INNER') == (1 if inner == 'INNER' else 0)
    assert 'wrote:' not in _zone_text(zones, ZoneKind.BODY)


# Issue #241: nested Outlook scope, later direct quotes, separator labels and
# prefixed Outlook ids.
@pytest.mark.parametrize("mode", ["latest", "structured"])
@pytest.mark.parametrize("lead", [
    f'<div class="gmail_attr">{BOB}</div><blockquote class="gmail_quote">OLD</blockquote>',
    f'{BOB}<br><blockquote>OLD</blockquote>',
    "<div>Thanks!</div>",
], ids=["gmail-attr-reply", "structural-reply", "no-evidence-wrapper"])
def test_241_nested_outlook_split_ends_with_enclosing_wrapper(tmp_path, mode, lead):
    html = (
        f'<div>TOP</div><div class="gmail_quote">{lead}'
        '<div><span>WRAPPED NOTE</span><div id="divRplyFwdMsg">From: Carol<br>Sent: Sun</div>'
        '<div>OUTLOOK HISTORY</div></div><div>TRAILING HISTORY</div></div>'
        f'<div>AFTER WRAPPER</div><div class="gmail_quote">{CAROL}<br><blockquote>LATER HISTORY</blockquote></div>'
    )
    result = segment_html_conversation(html)
    body = _zone_text(result.zones, ZoneKind.BODY)
    quoted = _zone_text(result.zones, ZoneKind.QUOTED)
    assert "outlook_divRplyFwdMsg" in result.rules_triggered
    for authored in ("TOP", "WRAPPED NOTE", "AFTER WRAPPER"):
        assert authored in body and authored not in quoted
    for history in ("From: Carol", "OUTLOOK HISTORY", "TRAILING HISTORY", "LATER HISTORY"):
        assert history in quoted and history not in body
    assert all(
        "<body" not in zone.content for zone in result.zones if zone.kind is ZoneKind.QUOTED
    )

    meta, rendered = _render(tmp_path, html, mode)
    authored = rendered.split("\n\n## ", 1)[0]
    assert "TOP" in authored and "AFTER WRAPPER" in authored
    assert "OUTLOOK HISTORY" not in authored and "LATER HISTORY" not in authored
    if mode == "latest":
        assert "OUTLOOK HISTORY" not in rendered and "TRAILING HISTORY" not in rendered
    else:
        assert rendered.count("OUTLOOK HISTORY") == rendered.count("TRAILING HISTORY") == 1
        assert "LATER HISTORY" in rendered and "thread_messages:" in meta


@pytest.mark.parametrize("mode", ["latest", "structured"])
def test_241_top_level_outlook_keeps_remainder(tmp_path, mode):
    html = '<div>TOP</div><div><div id="divRplyFwdMsg">From: Carol</div><div>OUTLOOK HISTORY</div></div><div>MORE</div>'
    zones = segment_html_conversation(html).zones
    assert _zone_text(zones, ZoneKind.BODY) == "TOP"
    assert "OUTLOOK HISTORY" in _zone_text(zones, ZoneKind.QUOTED)
    assert "MORE" in _zone_text(zones, ZoneKind.QUOTED)
    _, rendered = _render(tmp_path, html, mode)
    if mode == "latest":
        assert rendered == "TOP"
    else:
        assert rendered.split("\n\n## ", 1)[0] == "TOP" and "MORE" in rendered


@pytest.mark.parametrize("mode", ["latest", "structured"])
@pytest.mark.parametrize("cls", CLASSES)
def test_241_later_direct_quotes_are_history(tmp_path, mode, cls):
    html = (
        f'<div>TOP</div><div class="{cls}">{BOB}<br><blockquote>OLD</blockquote>'
        '<div>CURRENT AFTER</div><blockquote>SECOND</blockquote>'
        'BETWEEN<blockquote type="cite">THIRD</blockquote><div>TAIL</div></div>'
    )
    meta, rendered = _render(tmp_path, html, mode)
    authored = rendered.split("\n\n## ", 1)[0]
    assert authored.split() == ["TOP", "CURRENT", "AFTER", "BETWEEN", "TAIL"]
    if mode == "latest":
        assert not any(word in rendered for word in ("OLD", "SECOND", "THIRD"))
    else:
        assert "thread_messages: 1" in meta
        section = rendered.split("\n\n## ", 1)[1]
        assert section.index("OLD") < section.index("SECOND") < section.index("THIRD")


@pytest.mark.parametrize("mode", ["latest", "structured"])
def test_241_later_quotes_inside_a_forward_stay_with_it(tmp_path, mode):
    html = (
        f'<div>NOTE</div><div class="gmail_quote"><div class="gmail_attr">{MARKER}<br>From: Bob<br></div>'
        f'<div class="gmail_quote">{CAROL}<br><blockquote>OLD</blockquote>MID<blockquote>SECOND</blockquote></div></div>'
    )
    zones = segment_html_conversation(html).zones
    forwarded = _zone_text(zones, ZoneKind.FORWARDED_BODY)
    assert "SECOND" in forwarded and "MID" in forwarded
    assert "SECOND" not in _zone_text(zones, ZoneKind.QUOTED)


def _proton_reply(label="------- Original Message -------"):
    # Shape modeled on Proton's div-per-line reply wrapper; written by hand.
    return (
        '<div>Sounds good, see you then.</div>'
        '<div class="protonmail_quote">'
        f'<div>{label}<br></div>'
        f'<div> {BOB}<br></div>'
        '<div> <br></div>'
        '<blockquote class="protonmail_quote" type="cite"><div>OLD HISTORY</div></blockquote>'
        '</div>'
    )


@pytest.mark.parametrize("mode", ["latest", "structured"])
@pytest.mark.parametrize("label", [
    "------- Original Message -------",
    "----- Ursprüngliche Nachricht -----",
])
def test_241_proton_block_separator_label_joins_attribution(tmp_path, mode, label):
    html = _proton_reply(label)
    zones = segment_html_conversation(html).zones
    body = _zone_text(zones, ZoneKind.BODY)
    quoted = _zone_text(zones, ZoneKind.QUOTED)
    assert body.strip() == "Sounds good, see you then."
    assert label in quoted and BOB in quoted and "OLD HISTORY" in quoted

    meta, rendered = _render(tmp_path, html, mode)
    authored = rendered.split("\n\n## ", 1)[0]
    assert authored == "Sounds good, see you then."
    if mode == "structured":
        assert "thread_messages: 1" in meta and "## From Bob" in rendered
        assert "OLD HISTORY" in rendered


@pytest.mark.parametrize("mode", ["latest", "structured"])
@pytest.mark.parametrize("html", [
    f'<div>Hi<br>----- see below -----<br>{BOB}<br><blockquote class="gmail_quote">OLD</blockquote></div>',
    f'<div>TOP</div><div class="protonmail_quote">----- see below -----<br>{BOB}<br><blockquote class="protonmail_quote">OLD</blockquote></div>',
    _proton_reply("----- see below -----"),
], ids=["inline-bare-quote", "inline-wrapper", "block-wrapper"])
def test_241_authored_dashed_line_before_attribution_stays_body(tmp_path, mode, html):
    zones = segment_html_conversation(html).zones
    assert "----- see below -----" in _zone_text(zones, ZoneKind.BODY)
    quoted = _zone_text(zones, ZoneKind.QUOTED)
    assert "see below" not in quoted and BOB in quoted
    _, rendered = _render(tmp_path, html, mode)
    assert "see below" in rendered.split("\n\n## ", 1)[0]


def test_241_label_separated_by_text_or_image_is_not_joined():
    for gap in ("<div>AUTHORED</div>", '<div><img src="cid:x"></div>'):
        html = (
            '<div class="protonmail_quote"><div>------- Original Message -------</div>'
            f'{gap}<div>{BOB}</div><blockquote class="protonmail_quote">OLD</blockquote></div>'
        )
        zones = segment_html_conversation(html).zones
        assert "Original Message" in _zone_text(zones, ZoneKind.BODY)
        assert "Original Message" not in _zone_text(zones, ZoneKind.QUOTED)


@pytest.mark.parametrize("mode", ["latest", "structured"])
@pytest.mark.parametrize("prefix", ["x_", "x_x_", "x_x_x_"])
def test_241_prefixed_outlook_id_is_history(tmp_path, mode, prefix):
    html = f'<div>TOP</div><div id="{prefix}divRplyFwdMsg">From: Carol<br>Sent: Sun</div><div>OUTLOOK HISTORY</div>'
    result = segment_html_conversation(html)
    assert result.rules_triggered == ["outlook_divRplyFwdMsg"]
    assert _zone_text(result.zones, ZoneKind.BODY) == "TOP"
    assert "outlook" in detect_quote_patterns(html)
    _, rendered = _render(tmp_path, html, mode)
    if mode == "latest":
        assert rendered == "TOP"
    else:
        assert rendered.split("\n\n## ", 1)[0] == "TOP" and "OUTLOOK HISTORY" in rendered


@pytest.mark.parametrize("mode", ["latest", "structured"])
def test_241_prefixed_outlook_id_inside_history_stays_with_it(tmp_path, mode):
    html = (
        '<div>TOP</div><div id="x_divRplyFwdMsg">From: Carol</div><div>CAROL TEXT'
        '<div id="x_x_divRplyFwdMsg">From: Dave</div><div>DAVE TEXT</div></div>'
        f'<div>NOTE</div><div class="gmail_quote">{BOB}<br><blockquote>OLD'
        '<div id="x_divRplyFwdMsg">From: Erin</div><div>ERIN TEXT</div></blockquote></div>'
    )
    result = segment_html_conversation(html)
    assert result.rules_triggered == ["outlook_divRplyFwdMsg"]
    quoted = [zone.content for zone in result.zones if zone.kind is ZoneKind.QUOTED]
    assert len(quoted) == 1
    for history in ("CAROL TEXT", "DAVE TEXT", "ERIN TEXT"):
        assert quoted[0].count(history) == 1
    _, rendered = _render(tmp_path, html, mode)
    assert rendered.split("\n\n## ", 1)[0] == "TOP"


def test_241_prefixed_outlook_id_inside_reply_quote_keeps_reply_rule():
    html = f'<div>TOP</div><div class="gmail_quote">{BOB}<br><blockquote>OLD<div id="x_divRplyFwdMsg">From: Erin</div><div>ERIN TEXT</div></blockquote></div><div>AFTER</div>'
    result = segment_html_conversation(html)
    assert result.rules_triggered == ["gmail_quote"]
    assert "AFTER" in _zone_text(result.zones, ZoneKind.BODY)
    assert "ERIN TEXT" in _zone_text(result.zones, ZoneKind.QUOTED)


# #241 repair round 1: a reply planned by the scope wrapper after a nested
# Outlook boundary is taken once, with the Outlook history.
@pytest.mark.parametrize("mode", ["latest", "structured"])
def test_241_reply_after_nested_outlook_boundary_is_not_duplicated(tmp_path, mode):
    html = f'<div class="gmail_quote"><div id="divRplyFwdMsg">HEADER</div>{BOB}<br><blockquote>OLD</blockquote></div>AFTER'
    result = segment_html_conversation(html)
    quoted = "".join(z.content for z in result.zones if z.kind is ZoneKind.QUOTED)
    assert quoted.count("HEADER") == quoted.count(BOB) == quoted.count("OLD") == 1
    assert quoted.index("HEADER") < quoted.index(BOB) < quoted.index("OLD")
    assert _zone_text(result.zones, ZoneKind.BODY) == "AFTER"
    assert result.rules_triggered == ["outlook_divRplyFwdMsg"]
    meta, rendered = _render(tmp_path, html, mode)
    assert rendered.split("\n\n## ", 1)[0] == "AFTER"
    if mode == "latest":
        assert "OLD" not in rendered and "HEADER" not in rendered
    else:
        assert rendered.count("OLD") == rendered.count("HEADER") == 1
        assert rendered.count("## From Bob") == 1 and "thread_messages:" in meta


@pytest.mark.parametrize("mode", ["latest", "structured"])
@pytest.mark.parametrize("label, joins", [
    ("----- Original Message -----", True),
    ("----- see below -----", False),
])
def test_241_separator_label_before_gmail_attr(tmp_path, mode, label, joins):
    html = f'TOP<div class="gmail_quote"><div>{label}</div><div class="gmail_attr">{BOB}</div><blockquote>OLD</blockquote></div>'
    zones = segment_html_conversation(html).zones
    body = _zone_text(zones, ZoneKind.BODY)
    quoted = _zone_text(zones, ZoneKind.QUOTED)
    assert BOB in quoted and "OLD" in quoted and "wrote:" not in body
    assert (label in quoted) is joins and (label in body) is not joins
    _, rendered = _render(tmp_path, html, mode)
    authored = rendered.split("\n\n## ", 1)[0]
    assert "TOP" in authored and (label.strip("- ") in authored) is not joins
