"""Offline tests for the email benchmark Thread axis (scorer version 2).

The Thread axis measures recoverable turn structure: for each planted prior
turn, whether its fact is present (r), whether its speaker is named in the
turn's own span (a), and whether a Markdown block boundary separates the turn
from its neighbours (s), plus monotonic turn order on multi-turn threads.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any
from unittest.mock import patch

import pytest

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[2]), *sys.path]):
    from benchmarks.email_bench import charts, corpus, runner, scorer

BENCH_DIR = Path(__file__).resolve().parents[2] / "benchmarks" / "email_bench"
FIXTURES_DIR = BENCH_DIR / "fixtures"
RESULTS_DIR = BENCH_DIR / "results"
ENGINES = sorted(p.stem for p in RESULTS_DIR.glob("*.json"))
STRUCTURE_SUBCHECKS = {"headers", "links", "tables", "attachments", "calendar"}


def _truths() -> dict[str, corpus.FixtureTruth]:
    _manifest, truths = corpus.load_ground_truth(FIXTURES_DIR)
    return {t.id: t for t in truths}


def _report(engine: str) -> dict[str, Any]:
    return json.loads((RESULTS_DIR / f"{engine}.json").read_text(encoding="utf-8"))


def _saved_outputs(engine: str) -> dict[str, dict[str, Any]]:
    return json.loads((RESULTS_DIR / "outputs" / f"{engine}.json").read_text(encoding="utf-8"))["outputs"]


def _output_text(res: dict[str, Any]) -> str:
    return res["output"] if res["ok"] and isinstance(res["output"], str) else ""


def _row(engine: str, fixture_id: str) -> dict[str, Any]:
    return next(r for r in _report(engine)["fixtures"]["eml"] if r["id"] == fixture_id)


def _hdr(truth: corpus.FixtureTruth) -> str:
    return f"Subject: {truth.required_headers['subject']}\nFrom: {truth.required_headers['sender']}\n\n"


# --- provenance ---------------------------------------------------------------


def test_scorer_version_is_2_and_stamped_on_every_committed_report() -> None:
    assert scorer.SCORER_VERSION == "2"
    assert ENGINES and len(ENGINES) == 11
    for engine in ENGINES:
        report = _report(engine)
        assert report["scorer_version"] == "2", engine
        keys = list(report)
        assert keys[keys.index("schema_version") + 1] == "scorer_version", engine


def test_rescore_stamps_scorer_version_after_schema_version(tmp_path: Path) -> None:
    legacy = _report("stdlib-email")
    legacy.pop("scorer_version", None)
    legacy_path = tmp_path / "stdlib-email.json"
    legacy_path.write_text(runner.serialize_report(legacy), encoding="utf-8")
    rescored = runner.rescore_report(legacy_path, RESULTS_DIR / "outputs" / "stdlib-email.json", FIXTURES_DIR)
    keys = list(rescored)
    assert rescored["scorer_version"] == scorer.SCORER_VERSION
    assert keys[keys.index("schema_version") + 1] == "scorer_version"
    # A report that already carries a (stale) stamp is restamped in the same position.
    stale = {**legacy, "scorer_version": "1"}
    stale_path = tmp_path / "stale.json"
    stale_path.write_text(runner.serialize_report(stale), encoding="utf-8")
    again = runner.rescore_report(stale_path, RESULTS_DIR / "outputs" / "stdlib-email.json", FIXTURES_DIR)
    assert list(again) == keys and again["scorer_version"] == "2"


def test_run_engine_stamps_scorer_version(tmp_path: Path) -> None:
    report = runner.run_engine(
        "stdlib-email",
        fixtures_dir=FIXTURES_DIR,
        out_path=tmp_path / "stdlib.json",
        include_splitter=False,
        repeat=1,
    )
    keys = list(report)
    assert report["scorer_version"] == "2"
    assert keys[keys.index("schema_version") + 1] == "scorer_version"
    assert json.loads((tmp_path / "stdlib.json").read_text(encoding="utf-8"))["scorer_version"] == "2"


# --- line-aware normalization invariant ---------------------------------------


@pytest.mark.parametrize("engine", ENGINES)
def test_line_index_matches_global_normalization_on_committed_outputs(engine: str) -> None:
    truths = _truths()
    outputs = _saved_outputs(engine)
    located = 0
    for fid, truth in truths.items():
        if truth.kind != "eml":
            continue
        out = _output_text(outputs[f"eml::{fid}"])
        lines, folded, char_to_line = scorer._thread_document(out)
        # Per-line normalization joined with spaces equals global normalization of the same
        # body once non-fenced (and enclosing-fence) blockquote markers are dropped.
        fence_depths = scorer._fence_depths(lines)
        unquoted = [_unquote(ln, fd) for ln, fd in zip(lines, fence_depths)]
        global_fold = scorer._normalize_for_match("\n".join(unquoted)).casefold()
        assert folded == global_fold, (engine, fid)
        assert len(char_to_line) == len(folded)
        assert char_to_line == sorted(char_to_line)
        for text in [tf.fact for tf in truth.required_thread_facts] + list(truth.required_latest_facts):
            needle = scorer._normalize_for_match(text).casefold()
            span = scorer._locate_normalized(folded, char_to_line, text)
            assert (span is not None) == (needle in global_fold), (engine, fid, text)
            if span is None:
                continue
            located += 1
            char_start, char_end, line_start, line_end = span
            assert folded[char_start:char_end] == needle
            assert folded.find(needle) == char_start
            covered = " ".join(
                n
                for n in (scorer._normalize_for_match(ln).casefold() for ln in unquoted[line_start : line_end + 1])
                if n
            )
            assert needle in covered, (engine, fid, text)
            assert scorer._normalize_for_match(unquoted[line_start]).strip()
            assert scorer._normalize_for_match(unquoted[line_end]).strip()
    assert located > 0


def _unquote(line: str, fence_depth: int | None = None) -> str:
    return scorer._parse_quote_prefix(line, fence_depth)[1]


def test_line_index_preserves_literal_quote_marker_inside_fenced_code() -> None:
    lines, folded, _char_to_line = scorer._thread_document("~~~\n> sample\n~~~")
    fence_depths = scorer._fence_depths(lines)
    unquoted = [_unquote(ln, fd) for ln, fd in zip(lines, fence_depths)]
    assert unquoted == ["~~~", "> sample", "~~~"]
    assert folded == scorer._normalize_for_match("\n".join(unquoted)).casefold()
    assert "> sample" in folded


# --- committed rows carry consistent components --------------------------------


@pytest.mark.parametrize("engine", ENGINES)
def test_committed_rows_carry_thread_components_outside_subchecks(engine: str) -> None:
    truths = _truths()
    report = _report(engine)
    for row in report["fixtures"]["eml"]:
        truth = truths[row["id"]]
        for key in ("thread_attribution", "thread_turns", "thread_order"):
            assert key in row, (engine, row["id"], key)
        assert set(row["subchecks"]) <= STRUCTURE_SUBCHECKS, (engine, row["id"])
        if row["subchecks"]:
            mean = sum(row["subchecks"].values()) / len(row["subchecks"])
            assert row["structure_fidelity"] == pytest.approx(mean, abs=1e-4)
        n = len(truth.required_thread_facts)
        if row["thread_fidelity"] is None:
            assert (row["thread_attribution"], row["thread_turns"], row["thread_order"]) == (None, [], None)
            continue
        turns = row["thread_turns"]
        assert len(turns) == n
        assert (row["thread_order"] is None) == (n <= 1)
        for turn in turns:
            assert set(turn) == {"r", "a", "s"}
            assert turn["r"] in (0, 1) and turn["a"] in (0, 1) and turn["s"] in (0.0, 0.5, 1.0)
            assert turn["a"] <= turn["r"]
            assert turn["r"] == 1 or turn["s"] == 0.0
        recomputed = scorer.thread_score_from_components(turns, row["thread_order"])
        assert recomputed is not None
        assert round(recomputed, 4) == row["thread_fidelity"], (engine, row["id"])
        assert row["thread_attribution"] == round(sum(t["a"] for t in turns) / n, 4)
        gated = "raw_mime_passthrough" in row["misses"].get("gates", [])
        if gated:
            assert row["thread_fidelity"] == 0.0 and row["thread_attribution"] == 0.0
            assert all(t == {"r": 0, "a": 0, "s": 0.0} for t in turns)
            assert row["thread_order"] == (0.0 if n >= 2 else None)
            continue
        missed_facts = row["misses"].get("thread_facts", [])
        missed_speakers = row["misses"].get("thread_speakers", [])
        assert missed_facts == [tf.fact for tf, t in zip(truth.required_thread_facts, turns) if not t["r"]]
        assert missed_speakers == [tf.speaker for tf, t in zip(truth.required_thread_facts, turns) if not t["a"]]


def test_raw_mime_rows_are_zeroed_but_list_observed_misses() -> None:
    rows = [r for r in _report("markitdown")["fixtures"]["eml"] if r["thread_fidelity"] is not None]
    assert len(rows) == 22
    assert all("raw_mime_passthrough" in r["misses"]["gates"] for r in rows)

    five_turn = _truths()["gmail_03_five_turn_release"]
    turns = five_turn.required_thread_facts
    attributed = (
        _hdr(five_turn)
        + "\n".join(five_turn.required_latest_facts)
        + "\n\n"
        + "\n\n".join(f"**{tf.speaker}**: {tf.fact}" for tf in reversed(turns[1:]))
    )
    raw = scorer.score_eml_fixture("MIME-Version: 1.0\n\n" + attributed, five_turn)
    assert (raw["thread_fidelity"], raw["thread_attribution"], raw["thread_order"]) == (0.0, 0.0, 0.0)
    assert raw["thread_turns"] == [{"r": 0, "a": 0, "s": 0.0}] * 4
    assert raw["misses"]["thread_facts"] == [turns[0].fact]
    assert raw["misses"]["thread_speakers"] == [turns[0].speaker]

    one_turn = _truths()["gmail_01_two_turn_sync"]
    raw_one = scorer.score_eml_fixture("MIME-Version: 1.0\n\n" + _hdr(one_turn), one_turn)
    assert raw_one["thread_order"] is None and raw_one["thread_turns"] == [{"r": 0, "a": 0, "s": 0.0}]


# --- committed counterexamples ---------------------------------------------------


def test_docling_forwarded_attachment_without_speaker_scores_recall_only() -> None:
    row = _row("docling", "attach_06_forwarded_rfc822")
    assert row["thread_turns"] == [{"r": 1, "a": 0, "s": 0.0}]
    assert row["thread_order"] is None
    assert row["thread_attribution"] == 0.0
    assert row["thread_fidelity"] == 0.5


@pytest.mark.parametrize(
    ("engine", "turn", "expected"),
    [
        ("dead-letter-structured", {"r": 1, "a": 1, "s": 0.0}, 0.75),
        ("dead-letter-library", {"r": 1, "a": 1, "s": 0.0}, 0.75),
        ("docling", {"r": 1, "a": 1, "s": 0.5}, 0.875),
        ("opendockit", {"r": 1, "a": 1, "s": 1.0}, 1.0),
        ("stdlib-html2text", {"r": 1, "a": 1, "s": 1.0}, 1.0),
    ],
)
def test_inline_interleaved_reply_separation(engine: str, turn: dict[str, Any], expected: float) -> None:
    # dead-letter renders the quoted question and the inline answer as sibling paragraphs (no
    # boundary closes the quoted turn); docling keeps a literal "&gt;" prefix (half credit);
    # a real blockquote that ends before the answer separates the turns fully.
    row = _row(engine, "plain_02_inline_interleaved")
    assert row["thread_turns"] == [turn]
    assert row["thread_fidelity"] == expected


def test_collapsed_quote_line_loses_separation_only_for_collapsed_turns() -> None:
    # ezmd flattens three nested turns onto one blockquote line.
    row = _row("ezmd", "gmail_03_five_turn_release")
    assert [t["a"] for t in row["thread_turns"]] == [1, 1, 1, 1]
    assert [t["s"] for t in row["thread_turns"]] == [0.0, 0.0, 0.0, 1.0]
    assert row["thread_order"] == 1.0
    assert row["thread_fidelity"] == pytest.approx(0.85 * (3 * 0.75 + 1.0) / 4 + 0.15, abs=1e-4)


# --- format-neutral boundaries ---------------------------------------------------


@pytest.mark.parametrize("line", ["---", "***", "___", "* * *", " - - -", "_ _ _ _", "   ***", "*\t*\t*", "-\t- -\t"])
def test_thematic_breaks_are_recognized(line: str) -> None:
    assert scorer._THREAD_HR_RE.match(line)
    assert scorer._is_hr_line(line, False) and scorer._is_hr_line("> " + line, False)
    assert not scorer._is_hr_line(line, True)


@pytest.mark.parametrize("line", ["--", "**bold**", "- item", "-- ", "    ---", "*-*"])
def test_non_breaks_are_not_thematic_breaks(line: str) -> None:
    assert not scorer._THREAD_HR_RE.match(line)


def test_quote_depth_counts_markdown_and_literal_prefixes_separately() -> None:
    assert scorer._quote_depth("> a") == 1
    assert scorer._quote_depth(">> a") == 2
    assert scorer._quote_depth("> > a") == 2
    assert scorer._quote_depth("   > a") == 1
    assert scorer._quote_depth("    > a") == 0
    assert scorer._quote_depth("&gt; a") == 0
    assert scorer._quote_depth("\\> a") == 0
    assert scorer._literal_quote_depth("&gt; a") == 1
    assert scorer._literal_quote_depth("&gt;&gt; a") == 2
    assert scorer._literal_quote_depth("\\> \\> a") == 2
    assert scorer._literal_quote_depth("> a") == 0


def test_star_thematic_break_separates_turns() -> None:
    truth = _truths()["gmail_01_two_turn_sync"]
    (tf,) = truth.required_thread_facts
    latest = truth.required_latest_facts[0]
    with_break = f"{latest}\n* * *\n{tf.speaker} wrote:\n{tf.fact}\n"
    scored = scorer.score_eml_fixture(with_break, truth)
    assert scored["thread_turns"] == [{"r": 1, "a": 1, "s": 1.0}]
    assert scored["thread_fidelity"] == 1.0
    without_break = with_break.replace("* * *", "Thanks.")
    assert scorer.score_eml_fixture(without_break, truth)["thread_turns"] == [{"r": 1, "a": 1, "s": 0.5}]
    assert scorer.score_eml_fixture(without_break, truth)["thread_fidelity"] == 0.875


ATTRIBUTION_LINES = {
    "plain_04_german_attribution": "Am 01.03.2026 um 09:00 schrieb {speaker}:",
    "plain_05_french_attribution": "Le 1 mars 2026 à 09:00, {speaker} a écrit :",
    "gmail_01_two_turn_sync": "On Mon, Mar 2, 2026 at 9:00 AM {speaker} wrote:",
}


@pytest.mark.parametrize("fid", list(ATTRIBUTION_LINES))
def test_layouts_score_identically_across_languages(fid: str) -> None:
    truth = _truths()[fid]
    (tf,) = truth.required_thread_facts
    latest = truth.required_latest_facts[0]
    attribution = ATTRIBUTION_LINES[fid].format(speaker=tf.speaker)
    layouts = {
        "same_line": (f"{latest} {attribution} {tf.fact}\n", 0.0, 0.75),
        "line_breaks_only": (f"{latest}\n{attribution}\n{tf.fact}\n", 0.5, 0.875),
        "hard_breaks": (f"{latest}  \n{attribution}\\\n{tf.fact}\n", 0.5, 0.875),
        "literal_quote": (f"{latest}\n{attribution}\n&gt; {tf.fact}\n", 0.5, 0.875),
        "blank_line": (f"{latest}\n\n{attribution}\n{tf.fact}\n", 1.0, 1.0),
        "blockquote": (f"{latest}\n{attribution}\n> {tf.fact}\n", 1.0, 1.0),
        "heading": (f"{latest}\n## {attribution}\n{tf.fact}\n", 1.0, 1.0),
    }
    for name, (text, sep, fidelity) in layouts.items():
        scored = scorer.score_eml_fixture(_hdr(truth) + text, truth)
        assert scored["thread_turns"] == [{"r": 1, "a": 1, "s": sep}], (fid, name)
        assert scored["thread_fidelity"] == fidelity, (fid, name)


def test_quote_depth_change_separates_turns_without_blank_lines() -> None:
    truth = _truths()["apple_01_nested_reply"]
    alice, bob = truth.required_thread_facts
    md = (
        f"{truth.required_latest_facts[0]}\n"
        f"> On Mar 2, 2026, {bob.speaker} wrote:\n> {bob.fact}\n"
        f">> On Mar 2, 2026, {alice.speaker} wrote:\n>> {alice.fact}\n"
    )
    scored = scorer.score_eml_fixture(_hdr(truth) + md, truth)
    assert scored["thread_turns"] == [{"r": 1, "a": 1, "s": 1.0}] * 2
    assert scored["thread_order"] == 1.0
    assert scored["thread_fidelity"] == 1.0
    # Without speakers, a deeper quote still marks where each turn starts.
    unnamed = md.replace(bob.speaker, "someone").replace(alice.speaker, "someone")
    scored = scorer.score_eml_fixture(_hdr(truth) + unnamed, truth)
    assert scored["thread_turns"] == [{"r": 1, "a": 0, "s": 1.0}] * 2
    assert scored["thread_attribution"] == 0.0


def test_unattributed_turn_without_deeper_quote_earns_no_separation() -> None:
    truth = _truths()["gmail_01_two_turn_sync"]
    (tf,) = truth.required_thread_facts
    md = f"{truth.required_latest_facts[0]}\n\n{tf.fact}\n"
    scored = scorer.score_eml_fixture(_hdr(truth) + md, truth)
    assert scored["thread_turns"] == [{"r": 1, "a": 0, "s": 0.0}]
    # Ordering is not applicable on a single prior turn, so no free order credit.
    assert scored["thread_order"] is None
    assert scored["thread_fidelity"] == 0.5


# --- reply direction and ordering --------------------------------------------------


def _five_turn_docs() -> tuple[corpus.FixtureTruth, dict[str, str]]:
    five_turn = _truths()["gmail_03_five_turn_release"]
    turns = five_turn.required_thread_facts
    latest = "\n".join(five_turn.required_latest_facts)
    sender = five_turn.required_headers["sender"]
    blocks = "\n\n".join(f"**{tf.speaker}**: {tf.fact}" for tf in turns)
    docs = {
        "oldest_first_attributed": _hdr(five_turn) + blocks + f"\n\n**{sender}**: {latest}",
        "oldest_first_heading": _hdr(five_turn) + blocks + f"\n\n## Reply\n\n{latest}",
        "oldest_first_quoted_history": _hdr(five_turn)
        + "\n>\n".join(f"> **{tf.speaker}**: {tf.fact}" for tf in turns)
        + f"\n\n{latest}",
        "oldest_first_unattributed": _hdr(five_turn) + blocks + f"\n\n{latest}",
        "newest_first": _hdr(five_turn)
        + latest
        + "\n\n"
        + "\n\n".join(f"**{tf.speaker}**: {tf.fact}" for tf in reversed(turns)),
        "scrambled": _hdr(five_turn)
        + "\n\n".join(f"**{tf.speaker}**: {tf.fact}" for tf in [turns[2], turns[0], turns[3], turns[1]])
        + f"\n\n**{sender}**: {latest}",
    }
    return five_turn, docs


def test_oldest_first_needs_a_boundary_before_the_trailing_latest_reply() -> None:
    truth, docs = _five_turn_docs()
    for name in ("oldest_first_attributed", "oldest_first_heading", "oldest_first_quoted_history", "newest_first"):
        scored = scorer.score_eml_fixture(docs[name], truth)
        assert scored["thread_fidelity"] == 1.0, name
    unattributed = scorer.score_eml_fixture(docs["oldest_first_unattributed"], truth)
    # The last prior turn runs straight into the latest reply: who wrote the reply is ambiguous.
    assert [t["s"] for t in unattributed["thread_turns"]] == [1.0, 1.0, 1.0, 0.0]
    assert unattributed["thread_fidelity"] == pytest.approx(0.85 * (3 + 0.75) / 4 + 0.15, abs=1e-4)
    assert unattributed["thread_fidelity"] < 1.0


def test_scrambled_order_is_penalized() -> None:
    truth, docs = _five_turn_docs()
    scored = scorer.score_eml_fixture(docs["scrambled"], truth)
    assert scored["thread_turns"] == [{"r": 1, "a": 1, "s": 1.0}] * 4
    assert scored["thread_order"] == round(2 / 3, 4)
    assert scored["thread_fidelity"] == pytest.approx(0.85 + 0.15 * 2 / 3, abs=1e-4)
    assert scored["thread_fidelity"] < 1.0


def test_one_recovered_turn_of_many_earns_no_order_credit() -> None:
    truth, _docs = _five_turn_docs()
    tf = truth.required_thread_facts[2]
    scored = scorer.score_eml_fixture(_hdr(truth) + f"**{tf.speaker}**: {tf.fact}\n", truth)
    assert scored["thread_order"] == 0.0
    assert scored["thread_turns"][2] == {"r": 1, "a": 1, "s": 1.0}
    assert scored["thread_fidelity"] == pytest.approx(0.85 / 4, abs=1e-4)


# --- decoupled attribution and N/A shapes ---------------------------------------------


def test_thread_attribution_is_top_level_and_not_part_of_structure() -> None:
    truth, docs = _five_turn_docs()
    turns = truth.required_thread_facts
    top_list = (
        _hdr(truth)
        + "Participants: " + ", ".join(tf.speaker for tf in turns) + "\n\n"
        + "\n\n".join(tf.fact for tf in turns)
        + "\n\n" + "\n".join(truth.required_latest_facts)
    )
    weak = scorer.score_eml_fixture(top_list, truth)
    strong = scorer.score_eml_fixture(docs["oldest_first_attributed"], truth)
    assert "thread_attribution" not in weak["subchecks"]
    assert weak["thread_attribution"] == 0.25
    assert strong["thread_attribution"] == 1.0
    assert weak["subchecks"] == strong["subchecks"] == {"headers": 1.0}
    assert weak["structure_fidelity"] == strong["structure_fidelity"] == 1.0
    assert weak["thread_fidelity"] < 0.9


def test_not_applicable_rows_have_empty_components() -> None:
    truths = _truths()
    five_turn, docs = _five_turn_docs()
    not_thread = truths["rich_03_quarterly_metrics_table"]
    assert not not_thread.required_thread_facts
    cases = [
        scorer.score_eml_fixture("anything", not_thread),
        scorer.score_eml_fixture(docs["oldest_first_attributed"], five_turn, thread_mode="latest"),
        scorer.score_eml_fixture("MIME-Version: 1.0\n\n" + docs["newest_first"], five_turn, thread_mode="latest"),
    ]
    for scored in cases:
        assert scored["thread_fidelity"] is None
        assert (scored["thread_attribution"], scored["thread_turns"], scored["thread_order"]) == (None, [], None)
        assert "thread_facts" not in scored["misses"] and "thread_speakers" not in scored["misses"]

    failed = scorer.score_eml_fixture("", five_turn, error="RuntimeError: boom")
    assert failed["thread_fidelity"] == 0.0
    # Latest mode never scores Thread, so a failed latest conversion is not applicable either.
    failed_latest = scorer.score_eml_fixture("", five_turn, thread_mode="latest", error="RuntimeError: boom")
    assert failed_latest["failed"] is True
    assert (failed_latest["thread_fidelity"], failed_latest["thread_turns"], failed_latest["thread_order"]) == (
        None,
        [],
        None,
    )
    assert scorer.score_eml_fixture("", five_turn, thread_mode="full", error="boom")["thread_fidelity"] == 0.0
    latest_rows = [failed_latest, scorer.score_eml_fixture(docs["newest_first"], five_turn, thread_mode="latest")]
    assert scorer.aggregate_scores(latest_rows, [], [], thread_mode="latest", supports_native_mbox=False)[
        "thread_fidelity"
    ] is None
    assert (failed["thread_attribution"], failed["thread_turns"], failed["thread_order"]) == (None, [], None)
    failed_na = scorer.score_eml_fixture("", not_thread, error="RuntimeError: boom")
    assert (failed_na["thread_fidelity"], failed_na["thread_turns"], failed_na["thread_order"]) == (None, [], None)


# --- frontmatter -------------------------------------------------------------------------


def test_yaml_frontmatter_is_stripped_before_line_analysis() -> None:
    assert scorer._strip_frontmatter("---\nsubject: x\nto: Alice Chen\n---\n\nbody\n") == "\nbody\n"
    assert scorer._strip_frontmatter("---\nsubject: x\r\n---\r\nbody") == "body"
    # A leading thematic break is not frontmatter.
    hr_first = "---\n\nAlice Chen wrote:\n\nProposed text\n\n---\n"
    assert scorer._strip_frontmatter(hr_first) == hr_first
    assert scorer._strip_frontmatter("---\n**From:** Alice\n---\n") == "---\n**From:** Alice\n---\n"

    truth = _truths()["gmail_01_two_turn_sync"]
    (tf,) = truth.required_thread_facts
    named_in_frontmatter = f"---\nto: {tf.speaker}\n---\n\n{truth.required_latest_facts[0]}\n\n{tf.fact}\n"
    scored = scorer.score_eml_fixture(named_in_frontmatter, truth)
    assert scored["thread_turns"] == [{"r": 1, "a": 0, "s": 0.0}]
    assert scored["misses"]["thread_speakers"] == [tf.speaker]


# --- shared component formula -----------------------------------------------------------


def test_thread_score_from_components() -> None:
    full = {"r": 1, "a": 1, "s": 1.0}
    assert scorer.thread_score_from_components([], None) is None
    assert scorer.thread_score_from_components([{"r": 1, "a": 1, "s": 0.0}], None) == 0.75
    assert scorer.thread_score_from_components([{"r": 1, "a": 0, "s": 0.0}], None) == 0.5
    assert scorer.thread_score_from_components([{"r": 0, "a": 0, "s": 0.0}], None) == 0.0
    assert scorer.thread_score_from_components([full, full], 1.0) == pytest.approx(1.0)
    assert scorer.thread_score_from_components([full, full], 0.5) == pytest.approx(0.925)
    assert scorer.thread_score_from_components([full, full], None) == pytest.approx(0.85)
    assert scorer.thread_score_from_components([full, {"r": 1, "a": 1, "s": 0.5}], 1.0) == pytest.approx(
        0.85 * (1.0 + 0.875) / 2 + 0.15
    )
    # Weights are shared with the sensitivity analysis: recall base is 1 - attr_weight - sep_weight.
    half = [{"r": 1, "a": 1, "s": 0.5}]
    assert scorer.thread_score_from_components(half, None, sep_weight=0.0, attr_weight=0.0) == 1.0
    assert scorer.thread_score_from_components(half, None, sep_weight=0.5, attr_weight=0.0) == 0.75
    assert scorer.thread_score_from_components(half, None, sep_weight=0.2, attr_weight=0.4) == pytest.approx(0.9)


# --- frontmatter: linear scan, blank lines, unclosed blocks ---------------------------------


def test_frontmatter_with_blank_and_comment_lines_is_stripped() -> None:
    assert scorer._strip_frontmatter("---\nsubject: x\n\nto: Alice Chen\n---\nbody\n") == "body\n"
    assert scorer._strip_frontmatter("---\n\nsubject: x\n# comment\n  continued: y\n...\nbody") == "body"
    assert scorer._strip_frontmatter("---  \nsubject: x\t\n---\t\n\nbody") == "\nbody"
    assert scorer._strip_frontmatter("---\nsubject:\n---") == ""
    # PyYAML indentless sequence under an empty-valued key is valid YAML frontmatter.
    assert scorer._strip_frontmatter("---\nattachments:\n- q1-audit-report.pdf\n---\nbody\n") == "body\n"
    # Leading non-heading YAML comments (and heading-like comments closed with YAML-only "...").
    assert scorer._strip_frontmatter("---\n#export-metadata\nspeaker: Alice Chen\n...\nbody\n") == "body\n"
    assert scorer._strip_frontmatter("---\n#export-metadata\nspeaker: Alice Chen\n---\nbody\n") == "body\n"
    assert scorer._strip_frontmatter("---\n# export metadata\nspeaker: Alice Chen\n...\nbody\n") == "body\n"

    truth = _truths()["gmail_01_two_turn_sync"]
    (tf,) = truth.required_thread_facts
    # The planted speaker and fact appear only inside frontmatter that contains a blank line.
    planted = f"---\nsubject: x\n\nto: {tf.speaker}\nnote: {tf.fact}\n---\n\n{truth.required_latest_facts[0]}\n"
    scored = scorer.score_eml_fixture(planted, truth)
    assert scored["thread_turns"] == [{"r": 0, "a": 0, "s": 0.0}]
    assert scored["thread_fidelity"] == 0.0
    assert scored["misses"]["thread_facts"] == [tf.fact]

    # Leading YAML comment metadata closed with "..." is also stripped and earns no credit.
    commented = (
        f"---\n#export-metadata\nspeaker: {tf.speaker}\nfact: {tf.fact}\n...\n\n"
        f"{truth.required_latest_facts[0]}\n"
    )
    scored_commented = scorer.score_eml_fixture(commented, truth)
    assert scored_commented["thread_turns"] == [{"r": 0, "a": 0, "s": 0.0}]
    assert scored_commented["thread_fidelity"] == 0.0

    # Valid multi-word YAML keys ("Original sender:") stay stripped as frontmatter, earning zero credit.
    multiword_key = (
        f"---\nsubject: x\nOriginal sender: {tf.speaker}\nfact: {tf.fact}\n---\n"
        f"{truth.required_latest_facts[0]}\n"
    )
    scored_multiword = scorer.score_eml_fixture(multiword_key, truth)
    assert scored_multiword["thread_turns"] == [{"r": 0, "a": 0, "s": 0.0}]
    assert scored_multiword["thread_fidelity"] == 0.0

    # An HR-wrapped email turn ("From: Alice Chen\n\n<body prose>") is invalid YAML,
    # so it must stay visible rather than being stripped as frontmatter.
    hr_wrapped = f"---\nFrom: {tf.speaker}\n\n{tf.fact}\n---\n\n{truth.required_latest_facts[0]}\n"
    assert scorer._strip_frontmatter(hr_wrapped) == hr_wrapped
    scored_hr = scorer.score_eml_fixture(hr_wrapped, truth)
    assert scored_hr["thread_turns"][0]["r"] == 1
    assert scored_hr["thread_turns"][0]["a"] == 1
    # An indentless bullet after a non-empty value is also invalid YAML, so the turn stays visible.
    hr_bullet = f"---\nFrom: {tf.speaker}\n\n- {tf.fact}\n---\n"
    assert scorer._strip_frontmatter(hr_bullet) == hr_bullet


@pytest.mark.parametrize(
    "text",
    [
        "---\n\nAlice Chen wrote:\n\nProposed text\n\n---\n",  # opening thematic break
        "---\n# Title\nkey: value\n---\n",  # first non-blank line is not a YAML key
        "---\n---\nkey: value\n---\n",  # closed before any key
        "---\nkey: value\nno closing line\n",  # never closed
        "--- \n",
        "",
        "body only\n",
    ],
)
def test_text_that_is_not_frontmatter_is_preserved(text: str) -> None:
    assert scorer._strip_frontmatter(text) == text


def test_unclosed_frontmatter_scan_is_linear() -> None:
    # The former regex backtracked exponentially in the number of unclosed lines with two
    # non-blank characters (2 ** 64 paths here) and quadratically in one long line, so
    # either input would not finish; a linear scan returns at once.
    many_lines = "---\nsubject: x\n" + "ab\n" * 64
    long_line = "---\nsubject: x\n" + "a " * 200_000 + "\n"
    assert scorer._strip_frontmatter(many_lines) == many_lines
    assert scorer._strip_frontmatter(long_line) == long_line
    truth = _truths()["gmail_01_two_turn_sync"]
    assert scorer.score_eml_fixture(many_lines, truth)["thread_turns"] == [{"r": 0, "a": 0, "s": 0.0}]


# --- quoted soft wraps ----------------------------------------------------------------------


def test_fact_soft_wrapped_across_quoted_lines_is_recovered() -> None:
    truth = _truths()["gmail_03_five_turn_release"]
    maya = truth.required_thread_facts[0]
    assert maya.fact == "Release candidate GM-301 tagged at commit 8f19c2a."
    for prefix in ("> ", "> > ", ">  > ", ">    > "):
        md = (
            _hdr(truth)
            + truth.required_latest_facts[0]
            + f"\n\n{prefix}On Mon, {maya.speaker} wrote:\n{prefix}Release candidate GM-301\n"
            + f"{prefix}tagged at commit 8f19c2a.\n"
        )
        scored = scorer.score_eml_fixture(md, truth)
        assert scored["thread_turns"][0] == {"r": 1, "a": 1, "s": 1.0}, prefix
        assert maya.fact not in scored["misses"].get("thread_facts", []), prefix
    lines, folded, char_to_line = scorer._thread_document(
        _hdr(truth)
        + truth.required_latest_facts[0]
        + f"\n\n>  > On Mon, {maya.speaker} wrote:\n>  > Release candidate GM-301\n>  > tagged at commit 8f19c2a.\n"
    )
    start, end, line_start, line_end = scorer._locate_normalized(folded, char_to_line, maya.fact)
    assert (lines[line_start], lines[line_end]) == (">  > Release candidate GM-301", ">  > tagged at commit 8f19c2a.")
    assert ">" not in folded
    # Consistent quote prefix parsing: <= 3 spaces before nested ">" is depth 2, 4+ is indented code inside depth 1.
    assert scorer._parse_quote_prefix(">  > text") == (2, "text")
    assert scorer._parse_quote_prefix(">    > text") == (2, "text")
    assert scorer._parse_quote_prefix(">     > text") == (1, "    > text")
    assert scorer._quote_depth(">  > text") == 2
    assert scorer._quote_depth(">     > text") == 1
    assert scorer._fenced_lines([">  > ```", ">  > ## not heading", ">  > ```", ">  > ## heading"]) == [
        True, True, True, False
    ]


# --- headings and thematic breaks in blockquotes and code fences ------------------------------


def _apple_quoted(between_bob_and_alice: str, alice_head: str = "> ") -> tuple[corpus.FixtureTruth, str]:
    """Bob's then Alice's turn inside one blockquote, so quote depth cannot separate them."""
    truth = _truths()["apple_01_nested_reply"]
    alice, bob = truth.required_thread_facts
    md = (
        _hdr(truth)
        + f"{truth.required_latest_facts[0]}\n"
        + f"> {bob.speaker} wrote:\n> {bob.fact}\n"
        + between_bob_and_alice
        + f"{alice_head}{alice.speaker} wrote:\n> {alice.fact}\n"
    )
    return truth, md


def test_heading_inside_blockquote_separates_turns() -> None:
    truth, md = _apple_quoted("", alice_head="> ## ")
    scored = scorer.score_eml_fixture(md, truth)
    assert scored["thread_turns"] == [{"r": 1, "a": 1, "s": 1.0}] * 2
    truth, plain = _apple_quoted("")
    assert scorer.score_eml_fixture(plain, truth)["thread_turns"][0] == {"r": 1, "a": 1, "s": 0.5}


@pytest.mark.parametrize("hr", ["> * * *\n", "> ---\n", ">\t-\t-\t-\n"])
def test_thematic_break_inside_blockquote_separates_turns(hr: str) -> None:
    truth, md = _apple_quoted(hr)
    assert scorer.score_eml_fixture(md, truth)["thread_turns"] == [{"r": 1, "a": 1, "s": 1.0}] * 2
    truth, plain = _apple_quoted("> Thanks.\n")
    assert scorer.score_eml_fixture(plain, truth)["thread_turns"][0] == {"r": 1, "a": 1, "s": 0.5}


def test_tab_separated_thematic_break_separates_turns() -> None:
    truth = _truths()["gmail_01_two_turn_sync"]
    (tf,) = truth.required_thread_facts
    md = f"{truth.required_latest_facts[0]}\n*\t*\t*\n{tf.speaker} wrote:\n{tf.fact}\n"
    scored = scorer.score_eml_fixture(md, truth)
    assert scored["thread_turns"] == [{"r": 1, "a": 1, "s": 1.0}]
    assert scored["thread_fidelity"] == 1.0


@pytest.mark.parametrize("fence", ["```", "~~~~"])
def test_heading_inside_fenced_code_is_not_a_turn_boundary(fence: str) -> None:
    truth = _truths()["gmail_01_two_turn_sync"]
    (tf,) = truth.required_thread_facts
    latest = truth.required_latest_facts[0]
    # Turn start: a literal "## Speaker" line inside a code block only line-breaks the turn.
    fenced = f"{latest}\n{fence}text\n## {tf.speaker} wrote:\n{tf.fact}\n{fence}\n"
    assert scorer.score_eml_fixture(fenced, truth)["thread_turns"] == [{"r": 1, "a": 1, "s": 0.5}]
    unfenced = f"{latest}\n## {tf.speaker} wrote:\n{tf.fact}\n"
    assert scorer.score_eml_fixture(unfenced, truth)["thread_turns"] == [{"r": 1, "a": 1, "s": 1.0}]

    # Turn end: the same helper decides whether a heading marks where the latest reply starts.
    end_fenced = f"**{tf.speaker}**: {tf.fact}\n\n{fence}\n## Reply\n{fence}\n{latest}\n"
    assert scorer.score_eml_fixture(end_fenced, truth)["thread_turns"] == [{"r": 1, "a": 1, "s": 0.0}]
    end_unfenced = f"**{tf.speaker}**: {tf.fact}\n\n## Reply\n{latest}\n"
    assert scorer.score_eml_fixture(end_unfenced, truth)["thread_turns"] == [{"r": 1, "a": 1, "s": 1.0}]
    end_quoted = f"> **{tf.speaker}**: {tf.fact}\n> ## Reply\n> {latest}\n"
    assert scorer.score_eml_fixture(end_quoted, truth)["thread_turns"] == [{"r": 1, "a": 1, "s": 1.0}]

    # Inside a top-level fence, blank lines and literal ">" do not create turn boundaries.
    fenced_blank = f"{latest}\n{fence}text\n\n{tf.speaker} wrote:\n{tf.fact}\n{fence}\n"
    assert scorer.score_eml_fixture(fenced_blank, truth)["thread_turns"] == [{"r": 1, "a": 1, "s": 0.5}]
    fenced_quote = f"{latest}\n{fence}text\n> {tf.fact}\n{fence}\n"
    assert scorer.score_eml_fixture(fenced_quote, truth)["thread_turns"] == [{"r": 1, "a": 0, "s": 0.0}]
    # A real blank line before the fence still counts as a block boundary.
    blank_before_fence = f"{latest}\n\n{fence}text\n{tf.speaker} wrote:\n{tf.fact}\n{fence}\n"
    assert scorer.score_eml_fixture(blank_before_fence, truth)["thread_turns"] == [{"r": 1, "a": 1, "s": 1.0}]
    # End-of-turn literal quote prefix outside a fence still earns 0.5 when the following reply is fenced,
    # whereas a literal quote prefix inside a fence earns 0.0.
    lit_before_fenced_latest = f"{tf.speaker} wrote:\n&gt; {tf.fact}\n{fence}\n{latest}\n{fence}\n"
    assert scorer.score_eml_fixture(lit_before_fenced_latest, truth)["thread_turns"] == [{"r": 1, "a": 1, "s": 0.5}]
    lit_inside_fence = f"{fence}\n{tf.speaker} wrote:\n&gt; {tf.fact}\n{fence}\n{latest}\n"
    assert scorer.score_eml_fixture(lit_inside_fence, truth)["thread_turns"] == [{"r": 1, "a": 1, "s": 0.0}]

    # A fence opened inside an enclosing blockquote preserves that enclosing blockquote depth,
    # while inner literal ">" and blank ">" lines inside the fence do not add new boundaries.
    quoted_fence = f"{latest}\n> {fence}text\n> {tf.fact}\n> {fence}\n"
    assert scorer.score_eml_fixture(quoted_fence, truth)["thread_turns"] == [{"r": 1, "a": 0, "s": 1.0}]
    apple = _truths()["apple_01_nested_reply"]
    alice, bob = apple.required_thread_facts
    two_turns_in_quoted_fence = (
        f"{apple.required_latest_facts[0]}\n"
        f"> {fence}text\n"
        f"> {bob.speaker} wrote:\n> {bob.fact}\n"
        f">\n"
        f"> > {alice.fact}\n"
        f"> {fence}\n"
    )
    scored_q = scorer.score_eml_fixture(two_turns_in_quoted_fence, apple)
    # Bob enters the enclosing depth-1 blockquote (s=1.0), while Alice has neither speaker nor real depth change.
    assert scored_q["thread_turns"][1] == {"r": 1, "a": 1, "s": 1.0}
    assert scored_q["thread_turns"][0] == {"r": 1, "a": 0, "s": 0.0}


def test_fenced_lines_follow_commonmark_fences() -> None:
    lines = [
        "intro",
        "```python",
        "## not a heading",
        "~~~",  # a different character does not close
        "````",  # a longer run of the same character does
        "## heading",
        "> ~~~",
        "> ## quoted code",
        "> ~~~",
        "> ```",
        "> code",
        "after the blockquote ends",
        "~~~ unclosed",
        "> ~~~",  # inside a top-level fence a quoted fence line is content
        "## still code",
    ]
    assert scorer._fenced_lines(lines) == [
        False, True, True, True, True, False, True, True, True, True, True, False, True, True, True,
    ]
    assert scorer._fenced_lines(["``` a`b", "## x"]) == [False, False]  # backtick in the info string
    assert scorer._is_heading_line("> ## Speaker", False)
    assert scorer._is_heading_line(">> # Speaker", False)
    assert not scorer._is_heading_line("> ## Speaker", True)
    assert not scorer._is_heading_line("    ## indented code", False)


# --- attribution must precede the fact -------------------------------------------------------


def test_speaker_name_inside_the_fact_is_not_attribution() -> None:
    truth = corpus.FixtureTruth(
        id="synthetic_name_in_fact",
        filename="synthetic.eml",
        kind="eml",
        category="threads_plaintext",
        required_headers={"subject": "Review", "sender": "Bob Stone <bob@example.com>"},
        required_latest_facts=["Bob Stone will ship build GM-900 on Friday."],
        required_thread_facts=[
            corpus.ThreadFact(speaker="Alice Chen", fact="Alice Chen was invited to review GM-899.")
        ],
    )
    latest, (tf,) = truth.required_latest_facts[0], truth.required_thread_facts
    # Newest first: no speaker precedes the prior turn; its fact merely starts with the name.
    scored = scorer.score_eml_fixture(f"{latest}\n\n{tf.fact}\n", truth)
    assert scored["thread_turns"] == [{"r": 1, "a": 0, "s": 0.0}]
    assert scored["misses"]["thread_speakers"] == ["Alice Chen"]
    # Oldest first: the latest fact starting with the sender's name does not mark where the reply starts.
    scored = scorer.score_eml_fixture(f"**{tf.speaker}**: {tf.fact}\n\n{latest}\n", truth)
    assert scored["thread_turns"] == [{"r": 1, "a": 1, "s": 0.0}]
    named = scorer.score_eml_fixture(f"**{tf.speaker}**: {tf.fact}\n\n**Bob Stone**: {latest}\n", truth)
    assert named["thread_turns"] == [{"r": 1, "a": 1, "s": 1.0}]


# --- overlapping facts -------------------------------------------------------------------------


def _nested_fact_truth(*, short_first: bool) -> corpus.FixtureTruth:
    facts = [corpus.ThreadFact("Alice", "Approve plan A"), corpus.ThreadFact("Bob", "plan A")]
    return corpus.FixtureTruth(
        id="synthetic_nested_facts",
        filename="synthetic.eml",
        kind="eml",
        category="threads_plaintext",
        required_thread_facts=list(reversed(facts)) if short_first else facts,
    )


@pytest.mark.parametrize("short_first", [False, True])
def test_fact_contained_in_another_is_found_in_its_own_turn(short_first: bool) -> None:
    truth = _nested_fact_truth(short_first=short_first)
    md = "**Alice**: Approve plan A\n\n**Bob**: plan A\n"
    scored = scorer.score_eml_fixture(md, truth)
    assert scored["thread_turns"] == [{"r": 1, "a": 1, "s": 1.0}] * 2
    assert scored["thread_fidelity"] == 1.0

    lines, folded, char_to_line = scorer._thread_document(md)
    approve = scorer._locate_normalized(folded, char_to_line, "Approve plan A")
    plan = scorer._locate_normalized(folded, char_to_line, "plan A", [approve[:2]])
    assert plan[0] >= approve[1] and plan[2] == 2
    # Without claimed spans the first occurrence is used; when every occurrence overlaps, too.
    assert scorer._locate_normalized(folded, char_to_line, "plan A")[0] < approve[1]
    only_once = scorer._thread_document("Approve plan A\n")
    first = scorer._locate_normalized(only_once[1], only_once[2], "plan A", [(0, 14)])
    assert first[:2] == (8, 14)


# --- Thread losses in the scorecard --------------------------------------------------------------


def test_publisher_thread_separation_losses_are_listed() -> None:
    reports = [_report(engine) for engine in ENGINES]
    lines = charts._publisher_miss_lines(reports)
    plain_02 = [ln for ln in lines if ln.startswith("| `plain_02_inline_interleaved` |")]
    preset = [ln for ln in plain_02 if ln.endswith("| dead-letter (MCP preset) |")]
    assert preset == [
        "| `plain_02_inline_interleaved` | thread separation: 1 turn lost boundary credit (thread 0.75) "
        "| dead-letter (MCP preset) |"
    ]
    library = [ln for ln in plain_02 if ln.endswith("| dead-letter (library defaults, full thread) |")]
    assert len(library) == 1 and "noise kept: `SIG_NOISE_PT202`" in library[0]
    assert "thread separation: 1 turn lost boundary credit (thread 0.75)" in library[0]
    # After #340/#341/#342, plain_02_inline_interleaved is the preset's only lost-credit fixture,
    # while the library defaults row still lists its noise-suppression misses beside it.
    preset_fixtures = {ln.split(" | ")[0] for ln in lines if "dead-letter (MCP preset)" in ln or ln.endswith("| all |")}
    assert preset_fixtures == {"| `plain_02_inline_interleaved`"}
    library_fixtures = {
        ln.split(" | ")[0] for ln in lines if "dead-letter (library defaults, full thread)" in ln or ln.endswith("| all |")
    }
    assert {"| `plain_02_inline_interleaved`", "| `plain_01_top_post_quotes`", "| `attach_04_signature_logo_and_pixel`"} <= library_fixtures

    row = {"thread_fidelity": 0.6, "thread_turns": [{"r": 1, "a": 1, "s": 0.5}] * 2, "thread_order": 0.0}
    assert charts._thread_loss_parts(row) == [
        "thread separation: 2 turns lost boundary credit",
        "thread order: credit 0.00 (thread 0.60)",
    ]
    assert charts._thread_loss_parts({"thread_fidelity": 1.0, "thread_turns": [], "thread_order": None}) == []
    assert charts._thread_loss_parts({"thread_fidelity": None, "thread_turns": [], "thread_order": None}) == []
