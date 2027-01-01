"""Killable cost checks for quote detection, forward headings and style values."""

import subprocess
import sys
import textwrap

import pytest

_COST_SCRIPT = textwrap.dedent("""\
    import sys

    from dead_letter.core.forwarding import is_forward_marker_line, parse_forward_headers
    from dead_letter.core import hidden_text
    from dead_letter.core.quotes import detect_quote_patterns

    shape = sys.argv[1]
    quote_paragraphs = {
        'on_words_trailing_text': ('on ' * 64000 + 'wrote: x', False),
        'on_words_joined_wrote': ('ON ' * 64000 + 'xWrote:', False),
        'on_words_wrote_next_line': ('on ' * 64000 + '\\nwrote:', False),
        'on_words_attribution_next_line': ('on ' * 64000 + '\\nAlice wrote:', True),
    }
    heading_values = {
        'bold_openers': ' **a' * 64000,
        'underscore_openers': ' __a' * 64000,
        'underscore_openers_bold_word': ' __a' * 64000 + ' **b**',
        'mixed_openers': ' **a __b' * 32000,
    }
    style_checks = {
        'style_important_space_run': lambda: hidden_text._parse_style('margin:a' + ' ' * 320000 + 'b'),
        'style_clip_rect_openers': lambda: hidden_text._clip_rect_hidden('rect(' * 80000),
        'style_clip_path_inset_openers': lambda: hidden_text._clip_path_hidden('inset(' * 64000),
        'style_number_digit_runs': lambda: hidden_text._number_unit('1' * 80000 + '.' + '1' * 80000 + '#'),
        'style_background_openers': lambda: hidden_text._background_color('a( ' * 300000),
    }
    if shape in style_checks:
        style_checks[shape]()
    elif shape == 'header_value_space_run':
        parsed = parse_forward_headers('From: Carol' + ' ' * 160000 + 'x\\nSubject: Hi  \\n\\nBody.')
        assert parsed is not None
        assert parsed[0] == {'from': 'Carol x', 'subject': 'Hi'}
    elif shape == 'marker_line_backslash_run':
        assert not is_forward_marker_line('---------- Forwarded' + '\\\\' * 160000 + ' message ---------')
    elif shape in quote_paragraphs:
        text, expected = quote_paragraphs[shape]
        patterns = detect_quote_patterns('<p>' + text + '</p>')
        assert ('generic' in patterns) is expected, patterns
    else:
        value = heading_values[shape]
        parsed = parse_forward_headers('From: Carol <carol@example.test>\\nSubject:' + value + '\\n\\nBody.')
        assert parsed is not None
        assert parsed[1] == 'Body.'
        assert parsed[0]['subject'] == value.strip().replace('**b**', 'b')
    print(shape + ': done', flush=True)
""")


@pytest.mark.parametrize("shape", [
    "on_words_trailing_text", "on_words_joined_wrote", "on_words_wrote_next_line",
    "on_words_attribution_next_line",
    "bold_openers", "underscore_openers", "underscore_openers_bold_word", "mixed_openers",
    "header_value_space_run", "marker_line_backslash_run",
    "style_important_space_run", "style_clip_rect_openers", "style_clip_path_inset_openers",
    "style_number_digit_runs", "style_background_openers",
])
def test_quote_and_heading_cleanup_cost_in_killable_process(shape):
    # Each input took well over 20 seconds with the backtracking patterns and
    # takes milliseconds with the linear scans.
    result = subprocess.run(
        [sys.executable, "-c", _COST_SCRIPT, shape],
        capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert shape + ": done" in result.stdout



_CID_COST_SCRIPT = textwrap.dedent("""\
    import sys

    from dead_letter.core._pipeline import _rewrite_inline_image_refs

    shape = sys.argv[1]
    text = {
        'image_openers': '![' * 400000 + '(cid:a)',
        'image_openers_one_close': '![' * 400000 + '](x) (cid:a)',
        'image_openers_cid_text': '![(cid:a)' * 150000,
    }[shape]
    rewritten = _rewrite_inline_image_refs(text, None, embed_inline_images=False, stripped_cids={'a'})
    assert rewritten == text, rewritten[:80]
    print(shape + ': done', flush=True)
""")


@pytest.mark.parametrize("shape", ["image_openers", "image_openers_one_close", "image_openers_cid_text"])
def test_inline_image_reference_cost_in_killable_process(shape):
    # The reference pattern retried its image branch from every "![" up to
    # the next "]": over 20 seconds for these inputs, milliseconds now.
    result = subprocess.run(
        [sys.executable, "-c", _CID_COST_SCRIPT, shape],
        capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert shape + ": done" in result.stdout


def test_inline_image_reference_scan_matches_the_pattern():
    import random

    from dead_letter.core._pipeline import _CID_REFERENCE_RE, _cid_reference_matches

    rng = random.Random(186)
    alphabet = ["!", "[", "]", "(", ")", "cid:", "(cid:", "![", "](cid:", " ", "a", "\n", "x)"]
    for size in (1, 2, 3, 5, 8, 13, 30, 60):
        for _ in range(2000):
            text = "".join(rng.choice(alphabet) for _ in range(size))
            expected = [(m.span(), m.groupdict()) for m in _CID_REFERENCE_RE.finditer(text)]
            assert [(m.span(), m.groupdict()) for m in _cid_reference_matches(text)] == expected, text



_FOLD_COST_SCRIPT = textwrap.dedent("""\
    import sys

    from dead_letter.core.html_to_markdown_adapter import _fold_block_start_breaks

    shape = sys.argv[1]
    text = {
        'break_run_then_text': '\\n' * 400000 + 'x',
        'break_run_then_fence': '\\n' * 400000 + '```',
        'quote_marker_lines': '\\n>' * 200000 + 'x',
        'space_run_before_fenced_break': 'x' + ' ' * 400000 + '\\n```',
        'digit_run_after_break': '\\n' + '1' * 400000,
        'list_marker_lines_then_fence': '\\n1.' * 200000 + '~',
        'space_runs_between_markers': '\\n' + ' >' * 200000 + ' \\n' * 200000 + '```',
        'indented_breaks': ('\\n' + ' ' * 50) * 8000 + 'x',
        'unfolded_list_lines': '\\n- ' + 'a\\n- ' * 200000,
    }[shape]
    folded = _fold_block_start_breaks(text)
    assert ''.join(folded.split()) == ''.join(text.split())
    print(shape + ': done', flush=True)
""")


@pytest.mark.parametrize("shape", [
    "break_run_then_text", "break_run_then_fence", "quote_marker_lines", "space_run_before_fenced_break",
    "digit_run_after_break", "list_marker_lines_then_fence", "space_runs_between_markers",
    "indented_breaks", "unfolded_list_lines",
])
def test_line_break_fold_cost_in_killable_process(shape):
    # One scan over the text; each input takes milliseconds.
    result = subprocess.run(
        [sys.executable, "-c", _FOLD_COST_SCRIPT, shape],
        capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert shape + ": done" in result.stdout


_LOCALE_COST_SCRIPT = textwrap.dedent("""\
    import sys

    from dead_letter.core._flowed import decode_flowed
    from dead_letter.core.attribution import attribution_lead_lines, parse_attribution_line
    from dead_letter.core.types import ConversationZone, ConvertOptions, ZoneKind
    from dead_letter.core.zone_cleanup import cleanup_zones

    def strip_disclaimers(text):
        zone = ConversationZone(kind=ZoneKind.BODY, content=text, source_kind='plain', confidence=1.0)
        return cleanup_zones([zone], ConvertOptions(strip_disclaimers=True))[0].content

    shape = sys.argv[1]
    lines = {
        'parse_op': 'Op 1' + ' schreef x' * 99,
        'parse_heeft': 'Op 1' + ' heeft x geschreven' * 52,
        'parse_il': 'Il ' + '1:11 ' * 190,
        'parse_il_wrote': 'Il 2026 x' + ' ha scritto' * 90,
        'parse_ja': '2026/3/5 10:23 ' + '@>' * 490,
        'parse_ja_suffix': '2026/3/5 10:23 ' + 'のメール' * 240,
        'parse_zh': '2026/3/5 10:23 ' + '写道 ' * 320,
        'parse_zh_sender': '于2026/3/5 10:23' * 60,
        'parse_ru': '5 мая 2026 г. в 10:23, ' + ' написал' * 120,
        'parse_ru_address': '5 мая 2026 г. в 10:23, ' + '@>' * 480,
        'parse_spaces': '2026/3/5' + ' ' * 980,
        'parse_spaces_op': 'Op 1' + ' ' * 980,
        'parse_spaces_il': 'Il 2026' + ' ' * 980,
        'parse_spaces_zh': 'x' + ' ' * 980,
        'parse_spaces_ru': '5 мая 2026' + ' ' * 980,
        'parse_space_runs': '2026/3/5 x' + '   a' * 240,
    }
    blocks = {
        'block_labels': 'Von: x\\nGesendet: y\\nAn: z\\n' + 'Ab cd: x\\n' * 6000,
        'block_blank_lines': 'Von: x\\nGesendet: y\\nAn: z\\n' + 'Ab: x' + '\\n' * 60000 + 'x',
        'block_words': 'Von: x\\nGesendet: y\\nAn: z\\n' + 'a' * 60000,
        'block_spaces': 'Von:' + ' \\u00a0' * 30000,
    }
    if shape in lines:
        text = lines[shape]
        for candidate in (text, text + '\\n' + text[:900], text[:490] + '\\n' + text[:490]):
            assert parse_attribution_line(candidate + ' x') is None
            assert attribution_lead_lines((candidate + ' x:').split('\\n')) in (0, 1, 2)
    elif shape in blocks:
        assert parse_attribution_line(blocks[shape]) is None
    elif shape == 'disclaimer_spaces':
        text = 'x' + ('\\nDisclaimer' + ' ' * 2000 + 'x') * 200
        assert strip_disclaimers(text) == text
    elif shape == 'flowed_lines':
        assert decode_flowed('a \\n' * 400000, delsp=True) == 'a' * 399999 + 'a \\n'
    else:
        text = '> ' * 400000 + 'x'
        assert decode_flowed(text) == text
    print(shape + ': done', flush=True)
""")


@pytest.mark.parametrize("shape", [
    "parse_op", "parse_heeft", "parse_il", "parse_il_wrote", "parse_ja", "parse_ja_suffix", "parse_zh",
    "parse_zh_sender", "parse_ru", "parse_ru_address", "parse_spaces",
    "parse_spaces_op", "parse_spaces_il", "parse_spaces_zh", "parse_spaces_ru", "parse_space_runs",
    "block_labels", "block_blank_lines", "block_words", "block_spaces",
    "disclaimer_spaces", "flowed_lines", "flowed_quote_marks",
])
def test_localized_reply_cost_in_killable_process(shape):
    # The attribution lines are at the parser's 1,000-character limit, the
    # Outlook blocks near its 64 KiB one. Each input takes milliseconds.
    result = subprocess.run(
        [sys.executable, "-c", _LOCALE_COST_SCRIPT, shape],
        capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert shape + ": done" in result.stdout
