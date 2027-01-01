"""Behavioral and killable cost checks for the bounded reply reader."""

import subprocess
import sys
import textwrap
import warnings

import pytest


def test_bounded_reader_splits_standard_headers_and_respects_on_on_lookahead():
    from dead_letter.core.text_conversation import _BoundedEmailMessage, _PlainEmailMessage

    cases = [
        (
            "Hi\n\nOn Tue Alice wrote:\n> earlier",
            [("Hi", ""), ("On Tue Alice wrote:\n> earlier", "On Tue Alice wrote:")],
        ),
        (
            "Hi\nOn x y\nwrote:\nearlier",
            [("Hi", ""), ("On x y\nwrote:\nearlier", "On x y\nwrote:")],
        ),
        (
            "Hi\nOn On x y wrote:\nearlier",
            [("Hi\nOn On x y wrote:\nearlier", "")],
        ),
        (
            "Hi\nFrom: Alice\nSent: Monday\nTo: Bob\nSubject: X\nBody",
            [("Hi", ""), ("From: Alice\nSent: Monday\nTo: Bob\nSubject: X\nBody", "From: Alice\nSent: Monday\nTo: Bob\nSubject: X\nBody")],
        ),
        (
            "Hi\r\n\r\n-----Original Message-----\r\nEarlier",
            [("Hi", ""), ("-----Original Message-----\nEarlier", "-----Original Message-----")],
        ),
    ]
    for text, expected in cases:
        bounded = _BoundedEmailMessage(text).read()
        assert [(r.content, r.headers) for r in bounded.replies] == expected

    plain = _PlainEmailMessage("Hi\n\nOn Tue 1 Alice wrote:\n> earlier").read()
    assert [(r.content, r.headers) for r in plain.replies] == [
        ("Hi", ""),
        ("On Tue 1 Alice wrote:\n> earlier", "On Tue 1 Alice wrote:"),
    ]


def test_bounded_and_plain_readers_replace_more_than_eight_dividers_without_warnings():
    """All 32+ underscore/dash dividers normalize cleanly (no 8-divider cap or DeprecationWarning)."""
    from dead_letter.core.text_conversation import _BoundedEmailMessage, _PlainEmailMessage

    divider = "_" * 32
    blocks = [f"part {i}" for i in range(12)]
    text = f"\n\n{divider}\n".join(blocks) + "\n\nOn Tue, Jan 5, 2026 Alice wrote:\n> old"

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        bounded = _BoundedEmailMessage(text).read()
        plain = _PlainEmailMessage(text).read()

    assert not [w for w in caught if issubclass(w.category, DeprecationWarning)]
    # All 11 dividers are normalized in the matching text of both readers.
    assert divider not in bounded.text
    assert divider not in plain.text
    assert len(bounded.replies) == 2
    assert len(plain.replies) == 2
    assert "part 11" in bounded.replies[0].content
    assert "part 11" in plain.replies[0].content
    assert "> old" in bounded.replies[1].content
    assert "> old" in plain.replies[1].content


_CONVERSION_SCRIPT = textwrap.dedent("""\
    from email.message import EmailMessage
    from pathlib import Path
    import sys
    import time

    from dead_letter import convert
    from dead_letter.core.types import ConvertOptions, ThreadMode

    directory = Path(sys.argv[1])
    shape = sys.argv[2]
    candidates = {
        'on_line': 'On ' + 'x' * 32000,
        'on_words': 'Hi\\n\\nOn ' + 'x y ' * 8000,
        'on_lines': '\\n'.join('On ' + 'x' * 4096 for _ in range(20)),
        'from_stars': 'padding ' * 2000 + '\\nFrom: ' + '*' * 16000 + 'x',
        'disclaimers': 'CAUTION:.' * 8000,
        'newlines': 'before blank run' + '\\n' * 32000 + 'after blank run',
        'am_line': 'Am 1 ' + 'x' * 32000,
        'am_schrieb': 'Am 1' + ' schrieb x' * 3200,
        'am_schrieb_colons': 'Am 1 @' + ' schrieb x:' * 2900 + ' y',
        'am_lines': '\\n'.join('Am 1 @ schrieb ' + 'x:' * 2048 + ' y' for _ in range(20)),
        'le_ecrit': 'Le 1 @' + ' a écrit :' * 3200 + ' y',
        'le_lines': '\\n'.join('Le 1 @ ' + 'x' * 4096 for _ in range(20)),
        'el_escribio': 'El 1 @' + ' escribió:' * 3200 + ' y',
        'quoted_openers': '\\n'.join('> ' * 200 + 'Le 1 @' for _ in range(160)),
        'at_signs': 'Am 1 ' + '@' * 16000 + '\\n' + '@' * 16000,
        'addressed_times': '1:11 ' * 6400 + '<a@b>',
        'addressed_tokens': '1:11 ' + '<a@b' * 8000 + '>: y',
        'addressed_lines': '\\n'.join('1:11 ' + '<a@b>' * 800 + ' :x' for _ in range(20)),
        'bold_labels': '\\n'.join('**From:** x' for _ in range(4000)),
        'addressed_blank_lines': '\\n'.join('1:11 <a@b>:' + '\\n  ' * 400 + '\\nx' for _ in range(40)),
        'addressed_repeats': '\\n\\n'.join(['1:11 <a@b>:'] * 4000) + '\\n> q\\n\\nanswer',
        'indented_lines': '\\n'.join(' ' * 64 + 'x ' * 16000 for _ in range(20)),
        'op_schreef': 'Op 1 @' + ' schreef x:' * 2900 + ' y',
        'op_geschreven': 'Op 1 @ heeft' + ' geschreven:' * 2700 + ' y',
        'il_scritto': 'Il 1 @' + ' ha scritto:' * 2700 + ' y',
        'il_lines': '\\n'.join('Il 1 @ ' + 'x' * 4096 for _ in range(20)),
        'ja_suffixes': '2026/3/5 10:23 @' + 'のメール:' * 6400 + ' y',
        'ja_brackets': '2026/3/5 10:23 @' + '> ' * 16000 + ' y',
        'ja_stamps': '2026/3/5 10:23 ' * 2400 + ' y',
        'zh_wrote': '2026/3/5 10:23 @' + '写道：' * 10000 + ' y',
        'zh_sender_first': '于2026/3/5 10:23' * 2400 + ' y',
        'zh_openers': '于' * 32000,
        'ru_wrote': '5 мая 2026 @' + ' написал(а):' * 2900 + ' y',
        'ru_lines': '\\n'.join('5 мая 2026 @ ' + 'x' * 4096 for _ in range(20)),
        'dated_digits': '1' * 32000,
        'dated_dates': '1.1.11 ' * 5000,
        'dated_quotes': '\\n'.join('> ' * 2000 + 'Op 1 @' for _ in range(16)),
        'dated_blank_lines': '\\n'.join('Op 1 schreef x:' + '\\n  ' * 400 + '\\nx' for _ in range(40)),
        'localized_from_labels': '\\n'.join('Von: x' for _ in range(4000)),
        'localized_label_pairs': '\\n'.join('De : x\\nEnvoyé : y' for _ in range(2000)),
        'localized_empty_labels': 'Von:\\n\\n' * 4000,
        'localized_label_stars': '*' * 16000 + 'Von: ' + '*' * 16000,
    }
    if shape == 'html_pre':
        body = (
            '<html><body><p>AUTHORED_START</p><div id="divRplyFwdMsg">'
            '<b>From:</b> A &lt;a@example.test&gt;<br><b>Sent:</b> Monday<br>'
            '<b>To:</b> B<br><b>Subject:</b> synthetic</div><div><pre>'
            + '\\n' * 32000 + 'AUTHORED_END</pre></div></body></html>'
        )
        subtype = 'html'
    elif shape == 'html_pre_indented':
        body = (
            '<html><body><p>AUTHORED_START</p><div id="divRplyFwdMsg">'
            '<b>From:</b> A &lt;a@example.test&gt;<br><b>Sent:</b> Monday<br>'
            '<b>To:</b> B<br><b>Subject:</b> synthetic</div><div><pre>'
            + '\\n'.join(' ' * 16000 + 'x y' for _ in range(4))
            + '\\nAUTHORED_END</pre></div></body></html>'
        )
        subtype = 'html'
    else:
        candidate = candidates[shape]
        body = 'AUTHORED_START\\n' + candidate + '\\nAUTHORED_END'
        subtype = 'plain'
    message = EmailMessage()
    message['From'] = 'synthetic@example.test'
    message['Subject'] = 'Reply parser cost regression'
    message.set_content(body, subtype=subtype)
    source, output = directory / (shape + '.eml'), directory / (shape + '.md')
    source.write_bytes(bytes(message))
    elapsed_samples = []
    for _ in range(2):
        started = time.perf_counter()
        result = convert(source, output=output, options=ConvertOptions(thread_mode=ThreadMode.STRUCTURED))
        elapsed = time.perf_counter() - started
        elapsed_samples.append(elapsed)
        assert result.success, result.error
        rendered = output.read_text()
        for sentinel in ('AUTHORED_START', 'AUTHORED_END'):
            assert rendered.count(sentinel) == 1, sentinel
        if subtype == 'plain':
            # Markdown escapes and blank-line normalization do not remove authored text.
            compact = lambda value: ''.join(
                value.replace('\\\\', '').replace('&gt;', '>').replace('&lt;', '<').split()
            )
            assert compact(candidate) in compact(rendered), shape
    elapsed = min(elapsed_samples)
    print(f'{shape}: {elapsed:.6f}s; content preserved', flush=True)
    if len(sys.argv) < 4:
        assert elapsed < 2, elapsed
""")


@pytest.mark.parametrize("shape", [
    "on_line", "on_words", "on_lines", "from_stars", "disclaimers", "newlines", "html_pre",
    "am_line", "am_schrieb", "am_schrieb_colons", "am_lines", "le_ecrit", "le_lines",
    "el_escribio", "quoted_openers", "at_signs",
    "addressed_times", "addressed_tokens", "addressed_lines", "bold_labels",
    "addressed_blank_lines", "addressed_repeats", "indented_lines", "html_pre_indented",
    "op_schreef", "op_geschreven", "il_scritto", "il_lines", "ja_suffixes", "ja_brackets", "ja_stamps",
    "zh_wrote", "zh_sender_first", "zh_openers", "ru_wrote", "ru_lines", "dated_digits", "dated_dates",
    "dated_quotes", "dated_blank_lines", "localized_from_labels", "localized_label_pairs",
    "localized_empty_labels", "localized_label_stars",
])
def test_reply_parser_conversion_cost_in_killable_process(tmp_path, shape):
    result = subprocess.run(
        [sys.executable, "-c", _CONVERSION_SCRIPT, str(tmp_path), shape],
        capture_output=True, text=True, timeout=10, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "content preserved" in result.stdout
