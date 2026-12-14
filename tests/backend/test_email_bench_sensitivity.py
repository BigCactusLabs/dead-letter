"""Offline tests for the email benchmark rank-stability analysis (benchmarks/email_bench/sensitivity.py)."""

from __future__ import annotations

from collections import Counter
import copy
import json
import math
from pathlib import Path
import shutil
import sys
from typing import Any
from unittest.mock import patch

import pytest

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[2]), *sys.path]):
    from benchmarks.email_bench import charts, cli, scorer, sensitivity

BENCH_DIR = Path(__file__).resolve().parents[2] / "benchmarks" / "email_bench"
RESULTS_DIR = BENCH_DIR / "results"


@pytest.fixture(scope="module")
def reports() -> list[dict[str, Any]]:
    return charts.load_results(RESULTS_DIR)


@pytest.fixture(scope="module")
def full(reports: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in reports if r.get("thread_mode") != "latest"]


@pytest.fixture(scope="module")
def analysis(reports: list[dict[str, Any]]) -> dict[str, Any]:
    return sensitivity.analyze(reports)


def _synthetic(engine: str, axes: tuple[float | None, ...], *, sha: str = "a" * 64, mode: str = "full") -> dict[str, Any]:
    return {
        "engine": engine,
        "display_name": engine,
        "thread_mode": mode,
        "corpus_sha256": sha,
        "aggregates": dict(zip(sensitivity.AXES, axes)),
        "fixtures": {"eml": []},
    }


def _snapshot(root: Path) -> dict[str, tuple[int, int]]:
    return {p.relative_to(root).as_posix(): (p.stat().st_size, p.stat().st_mtime_ns) for p in root.rglob("*")}


# --- Equal-weight baseline ----------------------------------------------------


def test_equal_weight_integers_reproduce_every_committed_composite_and_order(
    full: list[dict[str, Any]], analysis: dict[str, Any]
) -> None:
    assert len(full) >= 2
    for report in full:
        ints = sensitivity.axis_ints(report)
        assert all(isinstance(v, int) for v in ints)
        base = sum(ints)
        assert sensitivity.weighted_scores([ints], sensitivity.EQUAL_WEIGHTS) == [base]
        assert sensitivity.display_score(base, sensitivity.EQUAL_WEIGHTS) == report["aggregates"]["composite_score"]
        # The composite's float mean and the exact rational integer mean agree.
        assert sensitivity.display_score(base, sensitivity.EQUAL_WEIGHTS) == scorer._headline_from_axes(
            report["aggregates"], "full"
        )

    # Same order as the scorecard (load_results), and the same competition ranks.
    assert [e["engine"] for e in analysis["engines"]] == [r["engine"] for r in full]
    composite_ranks = sensitivity.competition_ranks([round(r["aggregates"]["composite_score"] * 10_000) for r in full])
    assert tuple(e["equal_weight_rank"] for e in analysis["engines"]) == composite_ranks
    for entry, report in zip(analysis["engines"], full):
        assert entry["equal_weight_score"] == entry["committed_composite"] == report["aggregates"]["composite_score"]

    equal = analysis["profiles"][0]
    assert equal["name"] == "Equal (baseline)" and equal["weights"] == [1] * 6
    assert equal["kendall"]["tau_b"] == 1.0
    assert equal["reversals"]["count"] == 0 and equal["top3_churn"]["churn"] == 0.0


def test_missing_axis_counts_as_zero_like_the_composite() -> None:
    assert sensitivity.axis_int(None) == 0
    assert sensitivity.axis_int("0.5") == 0
    assert sensitivity.axis_int(True) == 0
    assert sensitivity.axis_int(0.9432) == 9432
    assert sensitivity.axis_int(1) == 10_000
    for bad in (float("nan"), float("inf"), float("-inf"), 1e308, 10**400, -0.1, 1.5):
        with pytest.raises(ValueError):
            sensitivity.axis_int(bad)
    report = _synthetic("x", (1.0, 0.9, 0.8, None, None, 0.5))
    assert sensitivity.axis_ints(report) == (10_000, 9_000, 8_000, 0, 0, 5_000)
    assert round(sum(sensitivity.axis_ints(report)) / 60_000, 4) == scorer._headline_from_axes(report["aggregates"], "full")
    # Exact midpoint 52941 / 60000 = 0.88235 rounds half-to-even to 0.8824 (avoiding binary float drift to 0.8823).
    assert sensitivity.display_score(52_941, sensitivity.EQUAL_WEIGHTS) == 0.8824


# --- Weight grids --------------------------------------------------------------


def test_simplex_vector_counts_and_weights() -> None:
    interior = sensitivity.simplex_vectors(1)
    closed = sensitivity.simplex_vectors(0)
    assert len(interior) == 11_628 == math.comb(19, 5)
    assert len(closed) == 53_130 == math.comb(25, 5)
    assert len(set(interior)) == len(interior) and len(set(closed)) == len(closed)
    assert all(sum(v) == 20 and min(v) >= 1 and len(v) == 6 for v in interior)
    assert all(sum(v) == 20 and min(v) >= 0 and len(v) == 6 for v in closed)
    assert set(interior) <= set(closed)

    for name, weights in sensitivity.NAMED_PROFILES:
        assert len(weights) == 6 and all(isinstance(w, int) and w >= 0 for w in weights)
        assert sum(weights) == (6 if name == "Equal (baseline)" else 20)
    loao = sensitivity.leave_one_out_profiles()
    assert len(loao) == 6
    for k, (_name, weights) in enumerate(loao):
        assert sum(weights) == 20 and weights[k] == 0
        assert all(w == 4 for i, w in enumerate(weights) if i != k)


def test_sweep_matches_brute_force_enumeration(full: list[dict[str, Any]], analysis: dict[str, Any]) -> None:
    axis_scores = [sensitivity.axis_ints(r) for r in full]
    for key, minimum in sensitivity.SIMPLEX_GRIDS:
        total, counts = sensitivity._rank_tuple_counts(axis_scores, minimum)
        brute = Counter(
            sensitivity.competition_ranks(sensitivity.weighted_scores(axis_scores, v))
            for v in sensitivity.simplex_vectors(minimum)
        )
        assert counts == dict(brute)
        assert total == analysis["simplex"][key]["vector_count"] == sum(brute.values())
        for i, stats in enumerate(analysis["simplex"][key]["engines"]):
            ranks = [r[i] for r in brute.elements()]
            assert stats["min_rank"] == min(ranks) and stats["max_rank"] == max(ranks)
            assert stats["rank1_count"] == ranks.count(1)
            assert stats["top3_count"] == sum(1 for r in ranks if r <= 3)
    assert analysis["simplex"]["interior"]["vector_count"] == 11_628
    assert analysis["simplex"]["closed"]["vector_count"] == 53_130


# --- Ties, Kendall tau-b, reversals, Top-3 --------------------------------------


def test_competition_ranking_and_top3_cutoff_ties() -> None:
    assert sensitivity.competition_ranks([10, 8, 8, 5]) == (1, 2, 2, 4)
    assert sensitivity.competition_ranks([5, 8, 10, 8]) == (4, 2, 1, 2)
    assert sensitivity.competition_ranks([7, 7, 7]) == (1, 1, 1)

    ranks = sensitivity.competition_ranks([9, 8, 7, 7, 1])
    assert ranks == (1, 2, 3, 3, 5)
    assert sensitivity.top_k(ranks) == {0, 1, 2, 3}
    churn = sensitivity.top_k_churn((1, 2, 3, 4, 5), ranks)
    assert churn["overlap"] == 3 and churn["other_size"] == 4 and churn["cutoff_tie"] is True
    assert churn["churn"] == 1.0 - 3 / 4
    plain = sensitivity.top_k_churn((1, 2, 3, 4), (1, 2, 4, 3))
    assert plain["cutoff_tie"] is False and plain["churn"] == 1.0 - 2 / 3
    assert sensitivity.top_k_churn((1, 2, 3, 4), (1, 2, 3, 4))["churn"] == 0.0


def test_kendall_tau_b_is_tie_adjusted() -> None:
    same = sensitivity.kendall_tau_b([4, 3, 2, 1], [40, 30, 20, 10])
    assert same["tau_b"] == 1.0 and same["concordant"] == 6 and same["discordant"] == 0
    assert sensitivity.kendall_tau_b([4, 3, 2, 1], [1, 2, 3, 4])["tau_b"] == -1.0

    # One tied pair in the second list: tau_b = (5 - 0) / sqrt(6 * 5).
    tied = sensitivity.kendall_tau_b([4, 3, 2, 1], [4, 3, 3, 1])
    assert (tied["concordant"], tied["discordant"]) == (5, 0)
    assert (tied["tied_pairs_reference"], tied["tied_pairs_other"]) == (0, 1)
    assert tied["tau_b"] == 5 / math.sqrt(30)

    # Zero denominator: 1.0 only when the rankings are identical.
    assert sensitivity.kendall_tau_b([5, 5, 5], [2, 2, 2])["tau_b"] == 1.0
    assert sensitivity.kendall_tau_b([5, 5, 5], [3, 2, 1])["tau_b"] == 0.0
    with pytest.raises(ValueError):
        sensitivity.kendall_tau_b([1, 2], [1])


def test_strict_reversals_exclude_tie_transitions() -> None:
    reference = [10, 8, 8, 5]
    other = [8, 10, 5, 8]
    # (0, 3) only becomes a tie and (1, 2) only leaves one: neither counts.
    assert sensitivity.strict_reversals(reference, other) == [(0, 1), (2, 3)]
    assert sensitivity.kendall_tau_b(reference, other)["discordant"] == 2
    # A pair is named higher-in-reference first, whatever the index order.
    assert sensitivity.strict_reversals([1, 2], [2, 1]) == [(1, 0)]
    assert sensitivity.strict_reversals([3, 3], [1, 2]) == []


# --- Pareto and families ----------------------------------------------------------


def test_pareto_undominated() -> None:
    assert sensitivity.pareto_undominated([(10, 10), (5, 5)]) == [True, False]
    assert sensitivity.pareto_undominated([(10, 10), (10, 9)]) == [True, False]
    # Strictly best on one axis is enough.
    assert sensitivity.pareto_undominated([(10, 0), (0, 10), (5, 5)]) == [True, True, True]
    # Identical scores do not dominate each other.
    assert sensitivity.pareto_undominated([(7, 7), (7, 7)]) == [True, True]


def test_dominated_rows_never_rank_first_at_interior_weightings(analysis: dict[str, Any]) -> None:
    interior = analysis["simplex"]["interior"]["engines"]
    for entry, stats in zip(analysis["engines"], interior):
        if not entry["pareto_undominated"]:
            assert stats["rank1_count"] == 0 and stats["min_rank"] >= 2


def test_family_deduplication_counts_dead_letter_presets_once(analysis: dict[str, Any]) -> None:
    assert sensitivity.family_of("dead-letter-structured") == "dead-letter"
    assert sensitivity.family_of("dead-letter-library") == "dead-letter"
    assert sensitivity.family_of("dead-letter") == "dead-letter"
    assert sensitivity.family_of("dead-letterish") == "dead-letterish"
    assert sensitivity.family_of("docling") == "docling"

    engines = ["dead-letter-structured", "dead-letter-library", "x", "y", "z"]
    axis_scores = [(9000,) * 6, (8900,) * 6, (8800,) * 6, (8700,) * 6, (8600,) * 6]
    sweep = sensitivity.simplex_sweep(axis_scores, engines, minimum=1)
    per_row = {e["engine"]: e for e in sweep["engines"]}
    per_family = {f["family"]: f for f in sweep["families"]}
    assert per_family["dead-letter"]["engines"] == ["dead-letter-structured", "dead-letter-library"]
    assert per_row["y"]["top3_share"] == 0.0 and per_family["y"]["top3_share"] == 1.0
    assert per_family["dead-letter"]["rank1_share"] == 1.0
    assert [f["family"] for f in sweep["families"]] == ["dead-letter", "x", "y", "z"]

    committed = {f["family"]: f for f in analysis["simplex"]["interior"]["families"]}
    assert committed["dead-letter"]["engines"] == ["dead-letter-structured", "dead-letter-library"]
    assert "dead-letter-latest" not in json.dumps(analysis["simplex"])


# --- Input validation ---------------------------------------------------------------


def test_latest_rows_are_skipped_and_corpus_mismatch_is_refused(reports: list[dict[str, Any]], analysis: dict[str, Any]) -> None:
    assert any(r.get("thread_mode") == "latest" for r in reports)
    assert all(e["engine"] != "dead-letter-latest" for e in analysis["engines"])
    assert len(analysis["engines"]) == sum(1 for r in reports if r.get("thread_mode") != "latest")

    a = _synthetic("a", (1.0,) * 6)
    b = _synthetic("b", (0.5,) * 6)
    latest = _synthetic("c", (0.9,) * 6, mode="latest")
    assert [r["engine"] for r in sensitivity.full_thread_reports([b, latest, a])] == ["a", "b"]
    with pytest.raises(ValueError, match="at least 2"):
        sensitivity.full_thread_reports([a, latest])
    with pytest.raises(ValueError, match="corpus_sha256"):
        sensitivity.analyze([a, _synthetic("b", (0.5,) * 6, sha="b" * 64)])
    with pytest.raises(ValueError, match="corpus_sha256"):
        sensitivity.analyze([a, _synthetic("b", (0.5,) * 6, sha="")])
    with pytest.raises(ValueError, match="distinct"):
        sensitivity.full_thread_reports([a, _synthetic("a", (0.5,) * 6)])
    assert sensitivity.comparable([a, b]) is True
    assert sensitivity.comparable([a, _synthetic("b", (0.5,) * 6, sha="b" * 64)]) is False

    # The scorecard leaves the section out when the reports cannot be compared.
    top = copy.deepcopy(next(r for r in reports if r.get("thread_mode") != "latest"))
    other = copy.deepcopy(top)
    other["engine"], other["display_name"], other["corpus_sha256"] = "other", "Other", "f" * 64
    assert "Rank Stability" not in charts.render_markdown_tables([top, other])
    assert "Rank Stability" not in charts.render_markdown_tables([top])
    assert "Rank Stability Under Other Weightings" in charts.render_markdown_tables(reports)


def test_reports_from_different_scorer_versions_are_never_compared(reports: list[dict[str, Any]]) -> None:
    assert sensitivity.scorer_version_of({}) == "1"
    assert sensitivity.scorer_version_of({"scorer_version": None}) == "1"
    assert sensitivity.scorer_version_of({"scorer_version": "2"}) == "2"

    a = _synthetic("a", (1.0,) * 6)
    b = _synthetic("b", (0.5,) * 6)
    current = {**a, "scorer_version": "2"}
    # Missing and None both mean the legacy version "1", so they compare with each other.
    assert sensitivity.comparable([a, {**b, "scorer_version": None}]) is True
    assert sensitivity.comparable([current, b]) is False
    with pytest.raises(ValueError, match="scorer_version"):
        sensitivity.analyze([current, b])

    top = copy.deepcopy(next(r for r in reports if r.get("thread_mode") != "latest"))
    legacy = copy.deepcopy(top)
    legacy["engine"], legacy["display_name"] = "legacy", "Legacy"
    legacy.pop("scorer_version")
    assert top["scorer_version"] == "2"
    assert charts._paired_cell(legacy, top, "full") is None
    assert charts._paired_cell(top, legacy, "full") is None
    assert charts._paired_difference_lines([top, legacy]) == []
    markdown = charts.render_markdown_tables([top, legacy])
    assert "Are The Rank Gaps Real?" not in markdown and "Rank Stability" not in markdown
    # Restamped with the same version, the same two reports are paired and ranked.
    legacy["scorer_version"] = "2"
    assert charts._paired_cell(legacy, top, "full") is not None
    assert "Rank Stability Under Other Weightings" in charts.render_markdown_tables([top, legacy])


def _swapping_pair(**extra: Any) -> list[dict[str, Any]]:
    """Two reports whose order flips under the RAG / Retrieval profile."""
    a = _synthetic("a", (0.5, 0.5, 0.5, 0.5, 0.5, 1.0))
    b = _synthetic("b", (0.5, 0.9, 0.5, 0.5, 0.5, 0.5))
    for report in (a, b):
        report.update(copy.deepcopy(extra))
    return [a, b]


def test_missing_fixture_rows_leave_swaps_unpaired_and_thread_sweep_unavailable() -> None:
    a, b = _swapping_pair()
    for report in (a, b):
        del report["fixtures"]
    result = sensitivity.analyze([a, b])
    # The aggregate weight sweep still runs.
    assert result["simplex"]["interior"]["vector_count"] == 11_628
    rag = next(p for p in result["profiles"] if p["name"] == "RAG / Retrieval")
    assert rag["reversals"]["count"] == 1
    assert rag["reversals"]["unpaired"] == [["a", "b"]]
    assert rag["reversals"]["significant"] == [] and rag["reversals"]["indistinguishable"] == []
    assert result["paired_ci95"] == [{"higher": "a", "lower": "b", "ci95": None}]
    assert result["thread_separation"]["available"] is False
    assert "eml rows" in result["thread_separation"]["reason"]
    markdown = "\n".join(sensitivity.stability_markdown_lines(result))
    assert "not pairable: a ↔ b" in markdown and "Not computed" in markdown

    # Empty fixture lists are no better than missing ones (never a spurious [0.0, 0.0]).
    empty = sensitivity.analyze(_swapping_pair())
    assert empty["paired_ci95"] == [{"higher": "a", "lower": "b", "ci95": None}]
    assert empty["thread_separation"]["available"] is False


def test_truncated_fixture_rows_leave_swaps_unpaired_and_thread_sweep_unavailable(
    reports: list[dict[str, Any]], full: list[dict[str, Any]], analysis: dict[str, Any]
) -> None:
    swapped = [
        pair
        for profile in analysis["profiles"]
        for bucket in ("significant", "indistinguishable")
        for pair in profile["reversals"][bucket]
    ]
    target = swapped[0][1]
    truncated = copy.deepcopy(full)
    report = next(r for r in truncated if r["engine"] == target)
    assert report["aggregates"]["eml_count"] == len(report["fixtures"]["eml"]) == 56
    report["fixtures"]["eml"] = report["fixtures"]["eml"][:1]
    with pytest.raises(ValueError, match="eml_count"):
        sensitivity.eml_rows(report)
    with pytest.raises(ValueError, match="eml_count"):
        sensitivity.thread_axis_at(report, 0.25)

    result = sensitivity.analyze(truncated)
    assert result["simplex"] == analysis["simplex"]
    involving = 0
    for profile in result["profiles"]:
        rev = profile["reversals"]
        for bucket in ("significant", "indistinguishable"):
            assert all(target not in pair for pair in rev[bucket])
        involving += sum(1 for pair in rev["unpaired"] if target in pair)
    assert involving > 0
    assert all(p["ci95"] is None for p in result["paired_ci95"] if target in (p["higher"], p["lower"]))
    assert result["thread_separation"]["available"] is False
    assert "eml_count" in result["thread_separation"]["reason"]

    # The scorecard's paired table does not pair the truncated row either.
    top = next(r for r in truncated if r["engine"] != target)
    assert charts._paired_cell(report, top, "full") is None
    duplicated = copy.deepcopy(full[0])
    duplicated["fixtures"]["eml"][1]["id"] = duplicated["fixtures"]["eml"][0]["id"]
    with pytest.raises(ValueError, match="distinct"):
        sensitivity.eml_rows(duplicated)

    # Removing aggregates.eml_count leaves coverage unknown, so even matching 1-fixture slices are refused.
    no_count = [copy.deepcopy(full[0]), copy.deepcopy(full[1])]
    for r in no_count:
        r["fixtures"]["eml"] = r["fixtures"]["eml"][:1]
        r["aggregates"].pop("eml_count", None)
    for bad_count in (None, 0, -1, True, "1"):
        probe = copy.deepcopy(no_count[0])
        if bad_count is not None:
            probe["aggregates"]["eml_count"] = bad_count
        with pytest.raises(ValueError, match="eml_count"):
            sensitivity.eml_rows(probe)
    assert charts._paired_cell(no_count[0], no_count[1], "full") is None
    no_count_analysis = sensitivity.analyze(no_count)
    assert no_count_analysis["simplex"]["interior"]["vector_count"] == 11_628
    assert no_count_analysis["thread_separation"]["available"] is False
    assert "eml_count" in no_count_analysis["thread_separation"]["reason"]
    assert all(p["ci95"] is None for p in no_count_analysis["paired_ci95"])


def test_paired_cell_rejects_missing_corpus_hash_and_partial_reports_degrade_cleanly(
    full: list[dict[str, Any]],
) -> None:
    # F20: both reports missing (or blank) corpus_sha256 must never pair.
    for bad_sha in (None, "", "   "):
        pair = [copy.deepcopy(full[0]), copy.deepcopy(full[1])]
        for r in pair:
            if bad_sha is None:
                r.pop("corpus_sha256", None)
            else:
                r["corpus_sha256"] = bad_sha
        assert charts._paired_cell(pair[0], pair[1], "full") is None
        assert charts._paired_difference_lines(pair) == []
        assert sensitivity.comparable(pair) is False

    # F21a: missing hidden_total in one fixture omits the paired cell rather than crashing scorecard rendering.
    missing_hidden = [copy.deepcopy(full[0]), copy.deepcopy(full[1])]
    missing_hidden[0]["fixtures"]["eml"][0].pop("hidden_total", None)
    assert charts._paired_cell(missing_hidden[0], missing_hidden[1], "full") is None
    rendered_missing_hidden = charts.render_markdown_tables(missing_hidden)
    assert "Core 6-Axis Scorecard" in rendered_missing_hidden
    assert "Are The Rank Gaps Real?" not in rendered_missing_hidden

    # F21b: publisher report with fixtures=None degrades gracefully in the loss table.
    null_fixtures = [copy.deepcopy(full[0]), copy.deepcopy(full[1])]
    null_fixtures[0]["fixtures"] = None
    assert isinstance(charts._publisher_miss_lines(null_fixtures), list)
    assert "Core 6-Axis Scorecard" in charts.render_markdown_tables(null_fixtures)

    # F21c: malformed turn dicts, out-of-domain values (including huge ints), and missing multi-turn
    # thread_order return an unavailable Thread sweep and preserve aggregate results.
    missing_sep = [copy.deepcopy(full[0]), copy.deepcopy(full[1])]
    row_with_turns = next(r for r in missing_sep[0]["fixtures"]["eml"] if r.get("thread_turns"))
    row_with_turns["thread_turns"][0].pop("s")
    with pytest.raises(ValueError, match=r"thread_turns\.s"):
        sensitivity.thread_axis_at(missing_sep[0], 0.25)
    partial_analysis = sensitivity.analyze(missing_sep)
    assert partial_analysis["simplex"]["interior"]["vector_count"] == 11_628
    assert partial_analysis["thread_separation"]["available"] is False
    assert "thread_turns.s" in partial_analysis["thread_separation"]["reason"]
    assert "Not computed" in "\n".join(sensitivity.stability_markdown_lines(partial_analysis))

    # Multi-turn fixture missing/null thread_order or out-of-domain r/a/s/order (including 10**400).
    for field, bad_val, pattern in (
        ("r", 2, r"thread_turns\.r"),
        ("a", True, r"thread_turns\.a"),
        ("s", 2, r"thread_turns\.s"),
        ("s", 10**400, r"thread_turns\.s"),
        ("order", None, r"thread_order"),
        ("order", 2, r"thread_order"),
        ("order", 10**400, r"thread_order"),
    ):
        probe = [copy.deepcopy(full[0]), copy.deepcopy(full[1])]
        multi = next(r for r in probe[0]["fixtures"]["eml"] if len(r.get("thread_turns") or []) >= 2)
        if field == "order":
            multi["thread_order"] = bad_val
        else:
            multi["thread_turns"][0][field] = bad_val
        with pytest.raises(ValueError, match=pattern):
            sensitivity.thread_axis_at(probe[0], 0.25)
        out = sensitivity.analyze(probe)
        assert out["simplex"]["interior"]["vector_count"] == 11_628
        assert out["thread_separation"]["available"] is False
        assert field.replace("order", "thread_order") in out["thread_separation"]["reason"]

    # Out-of-domain loss values (e.g. negative thread_order or bogus s) are omitted cleanly by charts.
    assert charts._thread_loss_parts(
        {"thread_fidelity": 0.6, "thread_turns": [{"r": 1, "a": 1, "s": -1}], "thread_order": -2}
    ) == []
    assert charts._thread_loss_parts(
        {"thread_fidelity": -0.5, "thread_turns": [{"r": 1, "a": 1, "s": 0.5}], "thread_order": 0.5}
    ) == []


# --- Thread separation weight ---------------------------------------------------------


def test_thread_separation_default_reproduces_committed_scores(full: list[dict[str, Any]], analysis: dict[str, Any]) -> None:
    for report in full:
        assert sensitivity.thread_axis_at(report, scorer.THREAD_SEP_WEIGHT) == report["aggregates"]["thread_fidelity"]
    thread = analysis["thread_separation"]
    assert thread["available"] is True and thread["reproduces_committed"] is True
    weights = [e["sep_weight"] for e in thread["weights"]]
    assert weights == [0.0, 0.10, 0.25, 0.35]
    default = next(e for e in thread["weights"] if e["is_default"])
    assert default["sep_weight"] == scorer.THREAD_SEP_WEIGHT == 0.25
    assert default["kendall"]["tau_b"] == 1.0 and default["reversals"]["count"] == 0
    for report in full:
        assert default["composite"][report["engine"]] == report["aggregates"]["composite_score"]
        assert default["thread"][report["engine"]] == report["aggregates"]["thread_fidelity"]


def test_thread_separation_failed_rows_score_zero() -> None:
    turn = {"r": 1, "a": 1, "s": 0.5}
    report = _synthetic("x", (1.0, 1.0, 1.0, None, 1.0, 1.0))
    report["aggregates"]["eml_count"] = 3
    report["fixtures"]["eml"] = [
        {"id": "ok", "failed": False, "thread_fidelity": 0.875, "thread_turns": [turn], "thread_order": None},
        {"id": "failed", "failed": True, "thread_fidelity": 0.0, "thread_turns": [], "thread_order": None},
        {"id": "n/a", "failed": False, "thread_fidelity": None, "thread_turns": [], "thread_order": None},
    ]
    for w in sensitivity.SEP_WEIGHTS:
        expected_ok = round(1.0 - 0.25 - w + 0.25 * 1 + w * 0.5, 4)
        assert sensitivity.thread_axis_at(report, w) == round((expected_ok + 0.0) / 2, 4)
    assert sensitivity.thread_axis_at(report, 0.25) == round(0.875 / 2, 4)

    # Without components to recompute from, the check is reported as unavailable.
    broken = copy.deepcopy(report)
    broken["fixtures"]["eml"][0]["thread_turns"] = []
    with pytest.raises(ValueError, match="thread_turns"):
        sensitivity.thread_axis_at(broken, 0.25)
    other = _synthetic("y", (0.5,) * 6)
    result = sensitivity.analyze([broken, other])
    assert result["thread_separation"]["available"] is False
    assert "Not computed" in "\n".join(sensitivity.stability_markdown_lines(result))


# --- Determinism, rendering and CLI ------------------------------------------------------


def test_analysis_is_deterministic(
    reports: list[dict[str, Any]], full: list[dict[str, Any]], analysis: dict[str, Any]
) -> None:
    axis_scores = [sensitivity.axis_ints(r) for r in full]
    engines = [r["engine"] for r in full]
    for key, minimum in sensitivity.SIMPLEX_GRIDS:
        sweep = sensitivity.simplex_sweep(axis_scores, engines, minimum=minimum)
        assert sweep == analysis["simplex"][key]
        assert sweep["vector_count"] == {"interior": 11_628, "closed": 53_130}[key]

    again = sensitivity.analyze(reports)
    assert json.dumps(again, sort_keys=True) == json.dumps(analysis, sort_keys=True)

    markdown = sensitivity.render_stability_markdown(reports)
    assert markdown == sensitivity.render_stability_markdown(reports)
    assert markdown.endswith("\n") and "\r" not in markdown
    assert "### Rank Stability Under Other Weightings" in markdown
    assert "11,628" in markdown and "53,130" in markdown
    assert "competition ranking (1, 2, 2, 4)" in markdown
    assert "Kendall τ-b" in markdown and "Top-3 churn" in markdown
    assert "S = 0.25 (scored)" in markdown
    for name, _weights in sensitivity.NAMED_PROFILES:
        assert f"| {name} |" in markdown
    # Every computed paired interval belongs to a swap that the tables name.
    swapped = {
        tuple(pair)
        for profile in analysis["profiles"]
        for bucket in ("significant", "indistinguishable", "unpaired")
        for pair in profile["reversals"][bucket]
    } | {
        tuple(pair)
        for entry in analysis["thread_separation"]["weights"]
        for bucket in ("significant", "indistinguishable", "unpaired")
        for pair in entry["reversals"][bucket]
    }
    assert {(p["higher"], p["lower"]) for p in analysis["paired_ci95"]} == swapped


def test_swap_significance_follows_the_paired_interval(full: list[dict[str, Any]], analysis: dict[str, Any]) -> None:
    by_engine = {r["engine"]: r for r in full}
    intervals = {(p["higher"], p["lower"]): p["ci95"] for p in analysis["paired_ci95"]}
    checked = 0
    for profile in analysis["profiles"]:
        rev = profile["reversals"]
        assert rev["count"] == len(rev["significant"]) + len(rev["indistinguishable"]) + len(rev["unpaired"])
        assert rev["count"] == profile["kendall"]["discordant"]
        for bucket in ("significant", "indistinguishable"):
            for higher, lower in rev[bucket]:
                assert by_engine[higher]["aggregates"]["composite_score"] > by_engine[lower]["aggregates"]["composite_score"]
                lo, hi = intervals[(higher, lower)]
                assert (lo > 0 or hi < 0) is (bucket == "significant")
                checked += 1
    assert checked > 0
    pair = analysis["paired_ci95"][0]
    direct = scorer.paired_headline_diff(
        by_engine[pair["higher"]]["fixtures"]["eml"], by_engine[pair["lower"]]["fixtures"]["eml"], thread_mode="full"
    )
    assert direct["ci95"] == pair["ci95"]


def test_cli_sensitivity_prints_markdown_and_json_and_writes_nothing(
    capsys: pytest.CaptureFixture[str], analysis: dict[str, Any]
) -> None:
    before = _snapshot(RESULTS_DIR)
    assert cli.main(["sensitivity", "--results-dir", str(RESULTS_DIR)]) == 0
    markdown = capsys.readouterr().out
    assert markdown.startswith("### Rank Stability Under Other Weightings\n")
    assert cli.main(["sensitivity", "--results-dir", str(RESULTS_DIR), "--format", "markdown"]) == 0
    assert capsys.readouterr().out == markdown
    assert cli.main(["sensitivity", "--results-dir", str(RESULTS_DIR), "--format", "json"]) == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["schema"] == sensitivity.SCHEMA
    assert parsed == json.loads(json.dumps(analysis))
    assert _snapshot(RESULTS_DIR) == before


def test_cli_sensitivity_errors_exit_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    assert cli.main(["sensitivity", "--results-dir", str(empty)]) == 2

    mixed = tmp_path / "mixed"
    mixed.mkdir()
    for name in ("dead-letter-structured.json", "ezmd.json"):
        shutil.copyfile(RESULTS_DIR / name, mixed / name)
    data = json.loads((mixed / "ezmd.json").read_text(encoding="utf-8"))
    data["corpus_sha256"] = "f" * 64
    (mixed / "ezmd.json").write_text(json.dumps(data), encoding="utf-8")
    assert cli.main(["sensitivity", "--results-dir", str(mixed), "--format", "json"]) == 2
    assert "corpus_sha256" in capsys.readouterr().err

    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "x.json").write_text("{not json", encoding="utf-8")
    assert cli.main(["sensitivity", "--results-dir", str(broken)]) == 2

    lone = tmp_path / "lone"
    lone.mkdir()
    shutil.copyfile(RESULTS_DIR / "dead-letter-structured.json", lone / "dead-letter-structured.json")
    shutil.copyfile(RESULTS_DIR / "dead-letter-latest.json", lone / "dead-letter-latest.json")
    assert cli.main(["sensitivity", "--results-dir", str(lone)]) == 2
    assert "at least 2" in capsys.readouterr().err

    overflow = tmp_path / "overflow"
    overflow.mkdir()
    for name in ("dead-letter-structured.json", "ezmd.json"):
        shutil.copyfile(RESULTS_DIR / name, overflow / name)
    data = json.loads((overflow / "dead-letter-structured.json").read_text(encoding="utf-8"))
    data["aggregates"]["thread_fidelity"] = 1e308
    (overflow / "dead-letter-structured.json").write_text(json.dumps(data), encoding="utf-8")
    assert cli.main(["sensitivity", "--results-dir", str(overflow)]) == 2
    assert "out of [0, 1] range" in capsys.readouterr().err
