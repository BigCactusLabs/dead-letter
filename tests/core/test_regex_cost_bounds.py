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
