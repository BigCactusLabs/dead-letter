"""Reply and forward detection keeps authored text (#373)."""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from dead_letter.core import ConvertOptions, convert
from dead_letter.core.types import ThreadMode

MODES = [ThreadMode.LATEST, ThreadMode.STRUCTURED]


def _markdown(tmp_path: Path, body: str, subtype: str = "plain", **options: object) -> str:
    directory = tmp_path / f"run{len(list(tmp_path.iterdir()))}"
    directory.mkdir()
    source, output = directory / "m.eml", directory / "m.md"
    source.write_text(
        "From: a@example.test\nSubject: s\nMIME-Version: 1.0\n"
        f"Content-Type: text/{subtype}; charset=utf-8\n"
        "Content-Transfer-Encoding: 8bit\n\n" + body + "\n",
        encoding="utf-8",
    )
    result = convert(source, output=output, options=ConvertOptions(**options))
    assert result.success, result.error
    return output.read_text(encoding="utf-8").split("---\n", 2)[2].strip()


# strip_disclaimers ----------------------------------------------------------

def test_sentence_starting_with_disclaimer_is_kept(tmp_path: Path) -> None:
    body = (
        "Hi team,\n\nDisclaimers in section 4 of the contract still need legal review.\n\n"
        "The rest of the contract is fine; please sign by Friday."
    )

    assert _markdown(tmp_path, body, strip_disclaimers=True) == body
    assert _markdown(tmp_path, "Hi.\n\nConfidentiality notices go out Monday.", strip_disclaimers=True) == (
        "Hi.\n\nConfidentiality notices go out Monday."
    )


@pytest.mark.parametrize(
    "block",
    [
        "Disclaimer: This message is confidential.",
        "DISCLAIMER\nThis message is confidential.",
        "Confidentiality Notice : This message is confidential.",
        "Disclaimer",
    ],
    ids=["colon", "own_line", "spaced_colon", "last_line"],
)
def test_disclaimer_block_is_still_removed(tmp_path: Path, block: str) -> None:
    body = f"Please sign by Friday.\n\n{block}"

    assert _markdown(tmp_path, body, strip_disclaimers=True) == "Please sign by Friday."
    assert block.split("\n")[-1] in _markdown(tmp_path, body)


def test_disclaimer_pattern_is_linear_in_killable_process() -> None:
    script = textwrap.dedent("""\
        import time

        from dead_letter.core.zone_cleanup import _DISCLAIMER_RE

        for name, text in {
            'long_line': '\\nDisclaimer' + ' ' * 100_000 + 'x',
            'short_lines': '\\nDisclaimer  x' * 10_000,
        }.items():
            started = time.perf_counter()
            assert _DISCLAIMER_RE.sub('', text) == text
            elapsed = time.perf_counter() - started
            assert elapsed < 2, (name, elapsed)
        print('disclaimer bounded')
    """)
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "disclaimer bounded" in result.stdout


# Structured attribution parsing ---------------------------------------------

_LINKED = '<a href="mailto:ivan@example.test">ivan@example.test</a>'


def _gmail_reply(address: str) -> str:
    return (
        '<div dir="ltr">Sounds good.</div><div class="gmail_quote">'
        '<div dir="ltr" class="gmail_attr">On Mon, Mar 4, 2024 at 9:00 AM Ivan &lt;'
        + address + '&gt; wrote:<br></div>'
        '<blockquote class="gmail_quote"><p>Earlier question?</p></blockquote></div>'
    )


@pytest.mark.parametrize("strip_quoted_headers", [False, True])
def test_gmail_linked_address_attribution_is_parsed(tmp_path: Path, strip_quoted_headers: bool) -> None:
    expected = (
        "Sounds good.\n\n## From Ivan <ivan@example.test> (Mon, Mar 4, 2024 at 9:00 AM)\n\n"
        "Earlier question?"
    )
    options = {"thread_mode": ThreadMode.STRUCTURED, "strip_quoted_headers": strip_quoted_headers}

    assert _markdown(tmp_path, _gmail_reply(_LINKED), "html", **options) == expected
    assert _markdown(tmp_path, _gmail_reply("ivan@example.test"), "html", **options) == expected


@pytest.mark.parametrize(
    ("line", "sender"),
    [
        ("On Mon, Mar 4, 2024 at 9:00 AM Ivan <<ivan@example.test>> wrote:", "Ivan <ivan@example.test>"),
        ("On Mon, Mar 4, 2024 at 9:00 AM Ivan\n<<ivan@example.test>> wrote:", "Ivan <ivan@example.test>"),
        ("Am Mo., 4. März 2024 um 09:00 Uhr schrieb Ivan <<ivan@example.test>>:", "Ivan <ivan@example.test>"),
        ("Le lun. 4 mars 2024 à 09:00, Ivan <<ivan@example.test>> a écrit :", "Ivan <ivan@example.test>"),
        ("El lun, 4 mar 2024 a las 9:00, Ivan <<ivan@example.test>> escribió:", "Ivan <ivan@example.test>"),
    ],
    ids=["gmail", "gmail_wrapped", "german", "french", "spanish"],
)
def test_linked_address_sender_loses_doubled_brackets(line: str, sender: str) -> None:
    from dead_letter.core.attribution import parse_attribution_line

    match = parse_attribution_line(f"{line}\n> Earlier.\n")

    assert match is not None
    assert match.metadata.from_ == sender
    assert match.matched_text == f"{line}\n"


def test_structured_reply_keeps_quoted_paragraph_breaks(tmp_path: Path) -> None:
    body = (
        "Sounds good.\n\nOn Mon, Mar 4, 2024 at 9:00 AM Ivan <ivan@example.test> wrote:\n"
        "> First paragraph.\n>\n> Second paragraph.\n> > \n> > Nested."
    )

    assert _markdown(tmp_path, body, thread_mode=ThreadMode.STRUCTURED) == (
        "Sounds good.\n\n## From Ivan <ivan@example.test> (Mon, Mar 4, 2024 at 9:00 AM)\n\n"
        "First paragraph.\n\nSecond paragraph.\n\nNested."
    )


def test_attribution_patterns_are_linear_in_killable_process() -> None:
    script = textwrap.dedent("""\
        import time

        from dead_letter.core.attribution import _strip_leading_quote_markers, parse_attribution_line

        for name, text in {
            'gmail_brackets': 'On Mon, Mar 4, 2024 at 9:00 AM ' + '<<a' * 30_000 + ' wrote:',
            'gmail_closers': 'On Mon, Mar 4, 2024 at 9:00 AM <' + 'a>>' * 30_000 + ' wrote:',
            'gmail_short_lines': 'On Mon, Mar 4, 2024 <<a>>\\n' * 10_000,
        }.items():
            if name == 'gmail_short_lines':
                assert text.count('\\n') == 10_000
            started = time.perf_counter()
            assert parse_attribution_line(text) is None
            elapsed = time.perf_counter() - started
            assert elapsed < 2, (name, elapsed)
        for name, text in {
            'quote_long_line': '> ' * 50_000 + 'x',
            'quote_short_lines': '>\\n> \\n> > x\\n' * 10_000,
        }.items():
            if name == 'quote_short_lines':
                assert text.count('\\n') == 30_000
            started = time.perf_counter()
            _strip_leading_quote_markers(text)
            elapsed = time.perf_counter() - started
            assert elapsed < 2, (name, elapsed)
        print('attribution bounded')
    """)
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "attribution bounded" in result.stdout


@pytest.mark.parametrize("space", ["\u00a0", "\u3000", "\u2002", "\t"])
def test_nested_quote_markers_accept_horizontal_space(tmp_path: Path, space: str) -> None:
    body = f"New.\nOn March 4, Ivan wrote:\n> First\n>\n>{space}> Older."
    assert _markdown(tmp_path, body, thread_mode="structured").endswith("First\n\nOlder.")


# Bare header blocks ------------------------------------------------------

@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "body",
    [
        "Please read the memo below.\n\nTo: All staff\nSubject: Office closure\n\n"
        "The office is closed on Friday.",
        "New contact form submission:\n\nName: Jane Doe\nFrom: jane@example.test\n"
        "Subject: Refund request\nMessage: I was charged twice for order 1234.",
        "Notes:\n\nFrom: the warehouse\nDate: tomorrow\n\nPallets arrive at noon.",
        "Routing:\n\nSent: Monday\nTo: Bob\nSubject: Q2\n\nPlease file it.",
    ],
    ids=["to_subject", "from_subject", "from_date", "no_from"],
)
def test_header_like_lines_without_an_outlook_block_stay_in_the_body(
    tmp_path: Path, body: str, mode: ThreadMode
) -> None:
    rendered = _markdown(tmp_path, body, thread_mode=mode)

    assert rendered == body
    assert "##" not in rendered


@pytest.mark.parametrize(
    "block",
    [
        "From: Carol <carol@example.test>\nSent: Monday, March 4, 2024 9:00 AM\n"
        "To: Nadia\nSubject: Budget",
        "From: Carol <carol@example.test>\nDate: Monday, March 4, 2024 9:00 AM\nTo: Nadia",
        "From: Carol <carol@example.test>\nSubject: Budget\nDate: Monday, March 4, 2024",
    ],
    ids=["outlook", "from_date_to", "apple_order"],
)
def test_outlook_style_header_block_still_starts_history(tmp_path: Path, block: str) -> None:
    body = f"Latest reply.\n\n{block}\n\nThe Q2 budget is capped at 10k."

    assert _markdown(tmp_path, body) == "Latest reply."
    structured = _markdown(tmp_path, body, thread_mode=ThreadMode.STRUCTURED)
    assert structured.startswith("Latest reply.\n\n## ")
    assert "The Q2 budget is capped at 10k." in structured


def test_header_block_counts_from_its_from_line(tmp_path: Path) -> None:
    body = (
        "Latest reply.\n\nTo: Nadia\nFrom: Carol <carol@example.test>\n"
        "Sent: Monday, March 4, 2024 9:00 AM\nSubject: Budget\n\nEarlier text."
    )

    assert _markdown(tmp_path, body) == "Latest reply.\n\nTo: Nadia"


def test_quoted_header_block_still_splits_history(tmp_path: Path) -> None:
    body = (
        "Latest reply.\n\n> From: Carol <carol@example.test>\n> Sent: Monday\n"
        "> To: Nadia\n> Subject: Budget\n>\n> Earlier text."
    )

    assert _markdown(tmp_path, body) == "Latest reply."


# English "On ... wrote:" ------------------------------------------------

@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "body",
    [
        "Team,\n\nOn reflection, I agree with what Bob wrote:\n\n"
        "We need to ship on Friday.\n\nNadia",
        "Hi Ivan,\n\nOn the budget question, here is what Carol\nwrote:\n\n"
        '"Spending is capped at 10k."\n\nNadia',
    ],
    ids=["one_line", "wrapped"],
)
def test_prose_on_wrote_line_stays_in_the_body(
    tmp_path: Path, body: str, mode: ThreadMode
) -> None:
    rendered = _markdown(tmp_path, body, thread_mode=mode)

    assert rendered.replace("\\", "") == body


@pytest.mark.parametrize(
    ("attribution", "history"),
    [
        ("On Sat, Carol wrote:", "> oldest"),
        ("On Sat, Carol wrote:", "\n> oldest"),
        ("On Mon, Mar 4, 2024 at 9:00 AM Ivan <ivan@example.test> wrote:", "Earlier text."),
        ("On Mon, Mar 4, 2024 at 9:00 AM Ivan <\nivan@example.test> wrote:", "Earlier text."),
        ("> On Sat, Carol wrote:", "> > oldest"),
    ],
    ids=["quoted_next", "quoted_after_blank", "dated", "dated_wrapped", "quoted_attribution"],
)
def test_real_on_wrote_attribution_still_starts_history(
    tmp_path: Path, attribution: str, history: str
) -> None:
    body = f"Latest reply.\n\n{attribution}\n{history}"

    assert _markdown(tmp_path, body) == "Latest reply."


def test_reply_header_filters_are_linear_in_killable_process() -> None:
    script = textwrap.dedent("""\
        import time

        from dead_letter.core.text_conversation import segment_text_conversation

        candidates = {
            'on_long_line': 'On ' + 'x' * 100_000 + ' wrote:',
            'on_short_lines': 'On x wrote:\\n' * 10_000,
            'on_blank_lines': ('On x wrote:' + '\\n' * 50) * 200,
            'labels_long_line': 'To: ' + 'x' * 100_000 + '\\nSubject: y',
            'labels_short_lines': 'To: a\\nSubject: b\\n' * 10_000,
            'quote_markers': 'From: a\\n' + '> ' * 50_000 + 'To: b',
        }
        for name, text in candidates.items():
            started = time.perf_counter()
            segment_text_conversation(text)
            elapsed = time.perf_counter() - started
            assert elapsed < 2, (name, elapsed)
        print('filters bounded')
    """)
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "filters bounded" in result.stdout



def test_attribution_splits_at_the_occurrence_that_passed(tmp_path: Path) -> None:
    body = (
        "Hi.\n\nOn Sat, Carol wrote:\nthat we should wait.\n\nAgreed.\n\n"
        "On Sat, Carol wrote:\n> Let's wait."
    )

    assert _markdown(tmp_path, body) == (
        "Hi.\n\nOn Sat, Carol wrote:\nthat we should wait.\n\nAgreed."
    )


def test_rejected_label_lines_leave_the_attribution_under_them(tmp_path: Path) -> None:
    body = (
        "Please route this.\n\nTo: Bob\nSubject: Q2\n"
        "On Mon, Mar 4, 2024 at 9:00 AM Carol <carol@example.test> wrote:\n> Earlier question?"
    )

    assert _markdown(tmp_path, body) == "Please route this.\n\nTo: Bob\nSubject: Q2"
    assert _markdown(tmp_path, body, thread_mode=ThreadMode.STRUCTURED) == (
        "Please route this.\n\nTo: Bob\nSubject: Q2\n\n"
        "## From Carol <carol@example.test> (Mon, Mar 4, 2024 at 9:00 AM)\n\nEarlier question?"
    )

@pytest.mark.parametrize("gap", ["", "\n"], ids=["direct", "blank_line"])
def test_attribution_over_an_indented_quote_splits(tmp_path: Path, gap: str) -> None:
    body = f"Thanks.\n\nOn Saturday, Carol wrote:\n{gap}  > earlier text"

    assert _markdown(tmp_path, body) == "Thanks."



@pytest.mark.parametrize("opener", ["On the other hand,", "On the other hand,\nsome prose"])
def test_dated_header_below_rejected_wrapped_candidate(tmp_path: Path, opener: str) -> None:
    text = f"Thanks.\n\n{opener}\nOn March 4, 2024, Carol wrote:\nold text"
    assert _markdown(tmp_path, text) == f"Thanks.\n\n{opener}"


def test_plain_body_spacing_survives_reply_detection(tmp_path: Path) -> None:
    body = "Table.  \n\n" + "-" * 40 + "\n\u3000First\n\u00a0Second"
    text = body + "\n\nOn March 4, Ivan wrote:\nearlier"
    assert _markdown(tmp_path, text) == body
    assert _markdown(tmp_path, "<p>Ship to:<br>Nadia<br>Main Street</p>", "html") == (
        "Ship to:  \nNadia  \nMain Street"
    )


def test_deleted_divider_does_not_create_a_different_split(tmp_path: Path) -> None:
    body = "Intro\n\n" + "-" * 32 + "\nOn March 4, Ivan wrote:\nearlier"
    assert _markdown(tmp_path, body) == "Intro\n\n" + "-" * 32


# Apple Mail quoted forwards -------------------------------------------------

_QUOTED_FORWARD = (
    "> Begin forwarded message:\n>\n"
    "> From: Carol <carol@example.test>\n> Subject: Budget\n"
    "> Date: March 4, 2024 at 9:00:00 AM GMT\n>\n> The Q2 budget is capped at 10k."
)


@pytest.mark.parametrize("note", ["FYI, see below:", "FYI, see below.", "Note：", "Contact:"])
def test_quoted_forward_after_a_note_ending_in_a_colon_is_kept(tmp_path: Path, note: str) -> None:
    latest = _markdown(tmp_path, f"{note}\n\n{_QUOTED_FORWARD}")

    assert latest.startswith(f"{note}\n\nBegin forwarded message:\n\nFrom: Carol")
    assert latest.endswith("The Q2 budget is capped at 10k.")
    structured = _markdown(tmp_path, f"{note}\n\n{_QUOTED_FORWARD}", thread_mode=ThreadMode.STRUCTURED)
    assert "## Forwarded from Carol <carol@example.test>" in structured


@pytest.mark.parametrize(
    "attribution",
    [
        "On Sat, Carol wrote:",
        "On Mon, Mar 4, 2024 at 9:00 AM Ivan <ivan@example.test> wrote:",
        "On Mon, Mar 4, 2024 at 9:00 AM Ivan <\nivan@example.test> wrote:",
        "Am 4. März 2024 um 09:00 schrieb Ivan <ivan@example.test>:",
        "Tue, 05 Mar 2024 09:30:00 +0100 от Ivan Petrov <ivan@example.test>:",
    ],
    ids=["english", "gmail", "gmail_wrapped", "german", "addressed"],
)
def test_quoted_forward_under_an_attribution_stays_reply_history(
    tmp_path: Path, attribution: str
) -> None:
    latest = _markdown(tmp_path, f"Latest reply.\n\n{attribution}\n{_QUOTED_FORWARD}")

    assert latest == "Latest reply."


def test_quoted_forward_attribution_check_is_linear_in_killable_process() -> None:
    script = textwrap.dedent("""\
        import time

        from dead_letter.core.text_conversation import segment_text_conversation

        forward = '> Begin forwarded message:\\n> From: Carol <c@example.test>\\n> body\\n'
        for name, text in {
            'long_note': 'x' * 100_000 + ':\\n' + forward,
            'many_notes': ('See below:\\n' + forward) * 2_000,
        }.items():
            started = time.perf_counter()
            segment_text_conversation(text, split_forwards=True)
            elapsed = time.perf_counter() - started
            assert elapsed < 2, (name, elapsed)
        print('quoted forwards bounded')
    """)
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "quoted forwards bounded" in result.stdout


@pytest.mark.parametrize(
    "attribution",
    [
        "On Mon, Mar 4, 2024 at 9:00 AM Ivan\n  <ivan@example.test> wrote:",
        "On Mon, Mar 4, 2024 at 9:00 AM\nIvan Petrov <ivan@example.test>\nwrote:",
    ],
    ids=["gmail_indented_address", "english_three_lines"],
)
def test_wrapped_attribution_over_a_quoted_forward_is_reply_history(
    tmp_path: Path, attribution: str
) -> None:
    latest = _markdown(tmp_path, f"Latest reply.\n\n{attribution}\n{_QUOTED_FORWARD}")

    assert latest == "Latest reply."




def test_colon_note_in_an_accepted_reply_keeps_base_zones() -> None:
    from dead_letter.core.text_conversation import segment_text_conversation

    text = ("My reply.\n\nOn March 4, 2024, Carol wrote:\nHere is the file:\n"
            "> Begin forwarded message:\n> From: Dave <d@example.test>\n> Subject: File\n>\n> Dave body")
    result = segment_text_conversation(text, split_forwards=True)
    assert [(z.kind.value, z.content) for z in result.zones] == [
        ("body", "My reply."),
        ("quoted", "On March 4, 2024, Carol wrote:\nHere is the file:\n> Begin forwarded message:"),
        ("quoted", "> From: Dave <d@example.test>\n> Subject: File\n>\n> Dave body"),
    ]


def test_marker_without_a_header_cannot_spend_the_reader_budget(tmp_path: Path) -> None:
    note = "Please" + " " * 730 + "see below:\n> Begin forwarded message:\n> prose"
    text = f"{note}\n\nOn March 4, 2024, Carol wrote:\nolder"
    assert _markdown(tmp_path, text) == note.replace(">", "&gt;")


def _forward_with_note(after: str) -> str:
    return (
        "FYI, see Carol's note.\n\n> Begin forwarded message:\n>\n"
        "> From: Carol <carol@example.test>\n> Subject: Budget\n>\n"
        "> The budget is attached.\n" + after
    )


def test_text_after_a_quoted_forward_stays_in_the_body(tmp_path: Path) -> None:
    body = _forward_with_note("\nMy take: we should approve it by Friday.")

    assert _markdown(tmp_path, body, thread_mode=ThreadMode.STRUCTURED) == (
        "FYI, see Carol's note.\n\nMy take: we should approve it by Friday.\n\n"
        "## Forwarded from Carol <carol@example.test> — Budget\n\nThe budget is attached."
    )
    assert _markdown(tmp_path, body) == (
        "FYI, see Carol's note.\n\nMy take: we should approve it by Friday.\n\n"
        "Begin forwarded message:\n\nFrom: Carol <carol@example.test>\nSubject: Budget\n\n"
        "The budget is attached."
    )


@pytest.mark.parametrize("mode", MODES)
def test_quoted_forward_keeps_its_blank_lines_and_wrapped_lines(tmp_path: Path, mode: ThreadMode) -> None:
    body = _forward_with_note(">\n> A long line that a mailer\nwrapped here.\n> Last line.")

    rendered = _markdown(tmp_path, body, thread_mode=mode)

    assert rendered.startswith("FYI, see Carol's note.\n\n")
    assert rendered.endswith("A long line that a mailer\nwrapped here.\nLast line.")

def test_quote_block_end_is_linear_in_killable_process() -> None:
    script = textwrap.dedent("""\
        import time

        from dead_letter.core.text_conversation import segment_text_conversation

        forward = '> Begin forwarded message:\\n> From: Carol <c@example.test>\\n'
        for name, text in {
            'long_line': forward + '> ' + 'x' * 100_000 + '\\nafter',
            'short_lines': forward + '> x\\ny\\n' * 10_000,
            'many_forwards': (forward + '> x\\n\\nnote\\n\\n') * 2_000,
        }.items():
            started = time.perf_counter()
            segment_text_conversation(text, split_forwards=True)
            elapsed = time.perf_counter() - started
            assert elapsed < 2, (name, elapsed)
        print('quote blocks bounded')
    """)
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "quote blocks bounded" in result.stdout


def _quoted(sender: str, subject: str, text: str) -> str:
    return (
        f"> Begin forwarded message:\n>\n> From: {sender} <{sender.lower()}@example.test>\n"
        f"> Subject: {subject}\n>\n> {text}\n"
    )


_SIGNATURE = "-- \nNadia\nNadia Corp"


def test_signature_before_a_quoted_forward_keeps_the_postscript(tmp_path: Path) -> None:
    body = f"FYI.\n{_SIGNATURE}\n\n" + _quoted("Carol", "Budget", "Attached.") + "\nPlease approve by Friday."

    assert _markdown(tmp_path, body, strip_signatures=True) == (
        "FYI.\n\nPlease approve by Friday.\n\nBegin forwarded message:\n\n"
        "From: Carol <carol@example.test>\nSubject: Budget\n\nAttached."
    )


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    ("trailer", "option"),
    [(_SIGNATURE, "strip_signatures"), ("Disclaimer: confidential.", "strip_disclaimers")],
    ids=["signature", "disclaimer"],
)
def test_cleanup_reads_text_after_a_quoted_forward_from_its_first_line(
    tmp_path: Path, mode: ThreadMode, trailer: str, option: str
) -> None:
    body = _quoted("Carol", "Budget", "Attached.") + "\n" + trailer

    rendered = _markdown(tmp_path, body, thread_mode=mode, **{option: True})

    assert rendered.endswith("Attached.")
    assert "Nadia" not in rendered
    assert "confidential" not in rendered

def test_notes_between_quoted_forwards_are_linear_in_killable_process() -> None:
    script = textwrap.dedent("""\
        import time

        from dead_letter.core.text_conversation import segment_text_conversation

        forward = '> Begin forwarded message:\\n> From: Carol <c@example.test>\\n> body\\n'
        for name, text in {
            'long_note': forward + 'x' * 100_000 + '\\n',
            'many_notes': (forward + 'Note.\\n') * 10_000,
        }.items():
            assert name != 'many_notes' or text.count('\\n') == 40_000
            for split in (False, True):
                started = time.perf_counter()
                segment_text_conversation(text, split_forwards=split, quoted_forwards=True)
                elapsed = time.perf_counter() - started
                assert elapsed < 2, (name, split, elapsed)
        print('notes bounded')
    """)
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "notes bounded" in result.stdout


@pytest.mark.parametrize("blank", ["", ">\n"])
def test_quoted_marker_uses_an_unquoted_header_without_moving_it(tmp_path: Path, blank: str) -> None:
    text = f"FYI.\n\n> Begin forwarded message:\n{blank}From: Bob <b@example.test>\nSubject: Hi\n\nBob body"
    assert _markdown(tmp_path, text, thread_mode="structured") == (
        "FYI.\n\n## Forwarded from Bob <b@example.test> — Hi\n\nBob body"
    )


def test_nested_forwards_stay_in_source_order_at_the_section_limit() -> None:
    from dead_letter.core.text_conversation import segment_text_conversation

    outer = "FYI.\n> Begin forwarded message:\n> From: Outer <o@example.test>\n>\n"
    nested = "".join(
        f"> Note {i}.\n>\n> > Begin forwarded message:\n> > From: S{i} <s{i}@example.test>\n"
        f"> >\n> > Body {i}\n>\n" for i in range(1, 66)
    )
    zones = segment_text_conversation(outer + nested, split_forwards=True).zones
    assert sum(z.kind.value == "forward_header" for z in zones) == 64
    assert [z.content.splitlines()[0] for z in zones if z.kind.value == "forwarded_body"] == [
        "From: Outer <o@example.test>", *(f"From: S{i} <s{i}@example.test>" for i in range(1, 64))
    ]
    assert zones[-1].content.index("Body 63") < zones[-1].content.index("Body 64") < zones[-1].content.index("Body 65")


@pytest.mark.parametrize("tail", [
    "Notes.\n  > history", "On March 4, Ivan wrote:\nhistory", "-------------------- Original Message -----",
    "**From:** Ivan\n**Date:** Tuesday", "Begin forwarded message:\nnot a header",
])
def test_ambiguous_forward_suffix_stays_in_forward(tmp_path: Path, tail: str) -> None:
    text = _forward_with_note("\n" + tail)
    actual = _markdown(tmp_path, text, thread_mode="structured")
    assert actual.startswith("FYI, see Carol's note.\n\n## Forwarded from Carol")
    assert "The budget is attached." in actual.split("## Forwarded", 1)[1]


def test_receipt_with_only_bold_from_and_date_stays_authored(tmp_path: Path) -> None:
    body = ("<p>Thanks for your order!</p><p><b>From:</b> Acme Store<br>"
            "<b>Date:</b> March 4, 2024</p><p>1 x Widget, Total: $10.00</p>")
    assert _markdown(tmp_path, body, "html") == (
        "Thanks for your order!\n\n**From:** Acme Store  \n**Date:** March 4, 2024\n\n1 x Widget, Total: $10.00"
    )


def test_inline_divider_does_not_change_unrelated_spacing() -> None:
    from dead_letter.core.text_conversation import segment_text_conversation

    source = "Intro\n\u2002line\nRule " + "-" * 40
    assert segment_text_conversation(source).zones[0].content == source.replace("\u2002", "")


def test_colon_notes_inside_an_outer_forward_keep_the_entire_base_section() -> None:
    from dead_letter.core.text_conversation import segment_text_conversation

    marker = "Begin forwarded message:"
    contents = (
        "From: Outer <o@example.test>\n\n"
        + "".join(
            f"Note {i}:\n\n> {marker}\n> From: S{i} <s{i}@example.test>\n>\n> Body {i}\n\n"
            for i in range(1, 66)
        )
    )
    quote = "\n".join(f"> {line}" if line else ">" for line in contents.rstrip().split("\n"))
    text = f"FYI.\n> {marker}\n{quote}"
    zones = segment_text_conversation(text, split_forwards=True).zones
    assert [(z.kind.value, z.content) for z in zones] == [
        ("body", "FYI."), ("forward_header", marker), ("forwarded_body", contents.rstrip()),
    ]


@pytest.mark.parametrize("split", [False, True])
def test_multiple_quoted_forwards_keep_the_base_zones(split: bool) -> None:
    from dead_letter.core.text_conversation import segment_text_conversation

    marker = "Begin forwarded message:"
    a = "From: Alice\nSubject: A\n\nBody A\n\nAnother."
    b = "From: Bob\nSubject: B\n\nBody B\n\nPostscript."
    text = (f"FYI.\n\n> {marker}\n> From: Alice\n> Subject: A\n>\n> Body A\n\nAnother.\n\n"
            f"> {marker}\n> From: Bob\n> Subject: B\n>\n> Body B\n\nPostscript.")
    zones = segment_text_conversation(text, quoted_forwards=True, split_forwards=split).zones
    expected = [("body", "FYI."), ("forward_header", marker)]
    if split:
        expected.extend([("forwarded_body", a), ("forward_header", marker), ("forwarded_body", b)])
    else:
        expected.append(("forwarded_body", f"{a}\n\n{marker}\n{b}"))
    assert [(z.kind.value, z.content) for z in zones] == expected


def test_outlook_separator_history_keeps_base_subsplits(tmp_path: Path) -> None:
    body = (
        "Disclaimer: this message is confidential.\n\n"
        "On Sat, Carol wrote:\nthat we should wait.\n\nAgreed.\n\n"
        "On Sat, Carol wrote:\n> Let's wait.\n\n"
        "________________________________\n"
        "From: Ivan <ivan@example.test>\nSent: Monday, March 4, 2024 9:00 AM\n\n"
        "Old text under a short Outlook block.\n"
        "-------- Forwarded Message --------\n"
        "Subject: Venue\nDate: Mon, 4 Mar 2024 09:00:00 +0000\n"
        "From: Erin <erin@example.test>\nTo: Nadia <nadia@example.test>\n\n"
        "The venue is booked."
    )
    rendered = _markdown(tmp_path, body, thread_mode=ThreadMode.STRUCTURED, strip_quoted_headers=True)
    assert rendered.startswith("Disclaimer: this message is confidential.\n\nOn Sat, Carol wrote:\nthat we should wait.\n\nAgreed.")
    assert "## Earlier message\n\nSubject: Venue\nDate: Mon, 4 Mar 2024 09:00:00 +0000" in rendered


def test_bold_pair_does_not_borrow_adjacent_unbolded_labels(tmp_path: Path) -> None:
    receipt_and_memo = (
        "**From:** Acme Store\n**Date:** March 4, 2024\n"
        "To: All staff\nSubject: Office closure\n\n"
        "**From:** Acme Store\n**To:** Nadia"
    )
    assert _markdown(tmp_path, receipt_and_memo) == receipt_and_memo

    receipt_above_reply = (
        "**From:** Acme Store\n**Date:** March 4, 2024\n"
        "From: Ivan <ivan@example.test>\nDate: Mon, 4 Mar 2024 09:00\n"
        "To: Nadia <nadia@example.test>\n\nOld text after a dated header."
    )
    assert _markdown(tmp_path, receipt_above_reply) == "**From:** Acme Store\n**Date:** March 4, 2024"


def test_bold_pair_inside_history_keeps_boundary_under_whitespace_budget(tmp_path: Path) -> None:
    spaces = " " * 1500
    body = (
        "On Mon, Mar 4, 2024 at 9:00 AM Ivan <ivan@example.test> wrote:\n"
        "> Newer.\n>\u00a0> This is older.\n"
        f"**From:** Acme{spaces}Store\n**Date:** March 4, 2024"
    )
    rendered = _markdown(tmp_path, body, thread_mode=ThreadMode.STRUCTURED)
    assert "## Earlier message\n\n**From:** Acme" in rendered


def test_forward_after_attribution_and_bold_pair_stays_in_reply_history(tmp_path: Path) -> None:
    body = (
        "Le lun. 4 mars 2024 à 09:00, Ivan <ivan@example.test> a écrit :\n"
        "> Earlier question?\n> More detail.\n\n"
        "**From:** Acme Store\n**Date:** March 4, 2024\n\n"
        "> Begin forwarded message:\n>\n"
        "> From: Carol <carol@example.test>\n> Subject: Budget\n"
        "> Date: March 4, 2024 at 9:00:00 AM GMT\n>\n> The Q2 budget is capped at 10k."
    )
    rendered = _markdown(tmp_path, body, thread_mode=ThreadMode.STRUCTURED)
    assert "## Forwarded" not in rendered


def test_quoted_forward_postscript_stops_at_second_quote_block(tmp_path: Path) -> None:
    body = (
        "> Begin forwarded message:\n>\n"
        "> From: Carol <carol@example.test>\n> Subject: Budget\n>\n"
        "> The budget is attached.\n\n"
        "> Newer quoted.\n>\u00a0> Older quoted.\n"
        "FYI, see below:\n\nWe need to ship on Friday."
    )
    rendered = _markdown(tmp_path, body, thread_mode=ThreadMode.STRUCTURED)
    assert rendered.startswith("## Forwarded from Carol <carol@example.test> — Budget\n\nThe budget is attached.")
    assert "We need to ship on Friday." in rendered
