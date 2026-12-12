"""Deterministic composite-weighting and rank-stability analysis.

The headline composite is the unweighted mean of six axes. This module asks how
much the full-thread ranking depends on that choice, using only the aggregate
axis scores already stored in each report (plus, for the Thread separation
check, the per-fixture components the scorer records). It never rewrites a
report and never changes the headline composite.

Arithmetic and tie rules (all stated again in the rendered output):

* Axis scores are converted to exact integers in ten-thousandths,
  ``int(round(value * 10_000))``. Reports store them rounded to 4 decimals, so
  the conversion is exact. An axis with no score (``None``) counts as 0, the
  same rule ``scorer._headline_from_axes`` applies to the composite.
* A weight vector is six non-negative integers. Profiles and simplex points
  sum to ``W = 20`` (5% steps); the equal-weight baseline is ``(1, 1, 1, 1, 1, 1)``
  (``W = 6``), so its integer score is the plain sum of the six axis integers
  and ``round(sum / 60_000, 4)`` is exactly the committed composite.
* Engines are compared on the integer dot product ``sum(w_k * s_k)``, which is
  identical on every CPU and OS: no float-epsilon splits or false ties.
* Ranks are standard competition ranks (1, 2, 2, 4):
  ``rank(i) = 1 + count(score_j > score_i)``. Top 3 is ``rank(i) <= 3``, so a
  tie across the cutoff can put more than three rows in it.
* Weight enumeration draws no random numbers. The paired 95% intervals used to
  classify swaps into resolved and unresolved gaps come from
  ``scorer.paired_headline_diff`` (fixed-seed fixture bootstrap), the same
  interval the scorecard's paired-difference table prints. A pair is only
  bootstrapped when both reports carry a per-fixture row for every scored
  fixture; otherwise its swaps are reported as not pairable.
* Only reports scored by the same ``scorer_version`` (absent means ``"1"``) on
  the same corpus are compared.
* Float operations are limited to ``+ - * / sqrt`` (and ``round`` for display).
"""

from __future__ import annotations

from collections import defaultdict
from itertools import combinations
import math
from operator import add
from typing import Any, Sequence

from .scorer import (
    THREAD_ATTR_WEIGHT,
    THREAD_SEP_WEIGHT,
    paired_headline_diff,
    thread_score_from_components,
)

SCHEMA = "email-bench-sensitivity/1"

AXES: tuple[str, ...] = (
    "mime_clean",
    "content_recall",
    "structure_fidelity",
    "thread_fidelity",
    "noise_suppression",
    "safety_score",
)
AXIS_LABELS: dict[str, str] = {
    "mime_clean": "MIME Clean",
    "content_recall": "Content",
    "structure_fidelity": "Structure",
    "thread_fidelity": "Thread",
    "noise_suppression": "Noise Suppr.",
    "safety_score": "Safety",
}

#: Axis scores are compared as integers in ten-thousandths.
SCALE = 10_000
#: Profile and simplex weights sum to this many 5% steps.
STEPS = 20
EQUAL_WEIGHTS: tuple[int, ...] = (1, 1, 1, 1, 1, 1)
TOP_K = 3

#: Named workload profiles: (name, integer weights in AXES order).
NAMED_PROFILES: tuple[tuple[str, tuple[int, ...]], ...] = (
    ("Equal (baseline)", EQUAL_WEIGHTS),
    ("Safety-first", (2, 3, 2, 2, 3, 8)),
    ("RAG / Retrieval", (2, 6, 4, 4, 3, 1)),
    ("Thread / Archival", (3, 4, 3, 7, 2, 1)),
    ("Clean corpus (no safety)", (4, 4, 4, 4, 4, 0)),
)

#: Thread separation weights S checked against the scored default.
SEP_WEIGHTS: tuple[float, ...] = (0.0, 0.10, 0.25, 0.35)

#: Simplex grids: (key, minimum integer weight per axis).
SIMPLEX_GRIDS: tuple[tuple[str, int], ...] = (("interior", 1), ("closed", 0))

PUBLISHER_FAMILY = "dead-letter"

TIE_RULE = (
    "Competition ranking (1, 2, 2, 4): rank = 1 + number of rows with a strictly higher integer score. "
    "Top 3 = every row with rank <= 3, so a tie across the cutoff can hold more than three rows."
)
REVERSAL_RULE = (
    "A strict reversal is a pair ordered strictly one way under the reference weights and strictly the "
    "other way under the profile. A pair that enters or leaves a tie is not counted."
)
CHURN_RULE = (
    "Top-3 churn = 1 - |Top3(reference) & Top3(profile)| / max(|Top3(reference)|, |Top3(profile)|), "
    "which is 1 - overlap / 3 when no tie crosses the rank-3 cutoff."
)


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------


def axis_int(value: Any) -> int:
    """Exact integer ten-thousandths of a stored axis score; ``None`` (and non-numbers) count as 0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    try:
        finite = math.isfinite(value)
    except OverflowError:
        finite = False
    if not finite:
        raise ValueError(f"non-finite axis score {value!r}")
    return int(round(value * SCALE))


def axis_ints(report: dict[str, Any]) -> tuple[int, ...]:
    """The six aggregate axis scores of a report as exact integers, in AXES order."""
    agg = report["aggregates"]
    return tuple(axis_int(agg.get(key)) for key in AXES)


def family_of(engine: str) -> str:
    """Engine family: every ``dead-letter-*`` preset is one engine, anything else is its own family."""
    if engine == PUBLISHER_FAMILY or engine.startswith(PUBLISHER_FAMILY + "-"):
        return PUBLISHER_FAMILY
    return engine


def scorer_version_of(report: dict[str, Any]) -> str:
    """The scorer version a report was scored with; a report without one predates the stamp (``"1"``)."""
    return str(report.get("scorer_version") or "1")


def eml_rows(report: dict[str, Any]) -> list[dict[str, Any]]:
    """A report's per-fixture ``.eml`` rows, validated as covering every scored fixture.

    Raises ValueError when the rows are missing or empty, when an id is missing,
    empty or repeated, or when ``aggregates.eml_count`` is missing, non-positive,
    not an integer, or differs from the number of rows (coverage cannot be established).
    """
    engine = report.get("engine")
    fixtures = report.get("fixtures")
    rows = fixtures.get("eml") if isinstance(fixtures, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"{engine}: report has no per-fixture eml rows")
    ids = [row.get("id") if isinstance(row, dict) else None for row in rows]
    if not all(isinstance(i, str) and i for i in ids) or len(set(ids)) != len(ids):
        raise ValueError(f"{engine}: per-fixture eml rows need distinct, non-empty ids")
    aggregates = report.get("aggregates")
    expected = aggregates.get("eml_count") if isinstance(aggregates, dict) else None
    if isinstance(expected, bool) or not isinstance(expected, int) or expected <= 0:
        raise ValueError(f"{engine}: aggregates.eml_count is missing or invalid ({expected!r})")
    if expected != len(rows):
        raise ValueError(
            f"{engine}: {len(rows)} per-fixture eml rows do not cover aggregates.eml_count = {expected!r}"
        )
    return rows


def full_thread_reports(reports: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Full-thread reports, validated as comparable and ordered by equal-weight score.

    Latest-message rows are skipped. Raises ValueError when fewer than two
    full-thread reports remain, when their ``corpus_sha256`` values are missing
    or differ, or their ``scorer_version`` values differ (incompatible runs are
    never compared), or when an engine id repeats. The order is equal-weight
    integer score descending, then engine id.
    """
    full = [r for r in reports if r.get("thread_mode") != "latest"]
    if len(full) < 2:
        raise ValueError(f"rank stability needs at least 2 full-thread reports, found {len(full)}")
    shas = sorted(
        {
            raw.strip() if isinstance(raw, str) else ""
            for r in full
            for raw in (r.get("corpus_sha256"),)
        }
    )
    if len(shas) != 1 or not shas[0]:
        shown = ", ".join(s[:12] or "<missing>" for s in shas)
        raise ValueError(f"full-thread reports do not share one corpus_sha256 ({shown}); refusing to compare them")
    versions = sorted({scorer_version_of(r) for r in full})
    if len(versions) != 1:
        raise ValueError(
            f"full-thread reports do not share one scorer_version ({', '.join(versions)}); refusing to compare them"
        )
    engines = [str(r.get("engine", "")) for r in full]
    if len(set(engines)) != len(engines) or not all(engines):
        raise ValueError("full-thread reports must have distinct, non-empty engine ids")
    return sorted(full, key=lambda r: (-sum(axis_ints(r)), str(r["engine"])))


def comparable(reports: Sequence[dict[str, Any]]) -> bool:
    """True when ``full_thread_reports`` would accept these reports."""
    try:
        full_thread_reports(reports)
    except (ValueError, KeyError, TypeError):
        return False
    return True


# ---------------------------------------------------------------------------
# Ranking primitives
# ---------------------------------------------------------------------------


def weighted_scores(axis_scores: Sequence[Sequence[int]], weights: Sequence[int]) -> list[int]:
    """Exact integer dot product of each engine's axis integers with the weights."""
    return [sum(w * s for w, s in zip(weights, scores)) for scores in axis_scores]


def display_score(dot: int, weights: Sequence[int]) -> float:
    """A weighted integer score on the 0-1 scale, rounded to 4 decimals for display."""
    return round(dot / (sum(weights) * SCALE), 4)


def competition_ranks(scores: Sequence[int]) -> tuple[int, ...]:
    """Standard competition ranks (1, 2, 2, 4): 1 + number of strictly higher scores."""
    # Ascending order; a repeated value keeps the rank of its last (highest) position.
    by_value = dict(zip(sorted(scores), range(len(scores), 0, -1)))
    return tuple(by_value[s] for s in scores)


def top_k(ranks: Sequence[int], k: int = TOP_K) -> frozenset[int]:
    """Indices with rank <= k (more than k of them when a tie crosses the cutoff)."""
    return frozenset(i for i, r in enumerate(ranks) if r <= k)


def _sign(x: int) -> int:
    return (x > 0) - (x < 0)


def kendall_tau_b(reference: Sequence[int], other: Sequence[int]) -> dict[str, Any]:
    """Exact tie-adjusted Kendall tau-b between two score lists over the same engines.

    tau_b = (C - D) / sqrt((N0 - T_ref) * (N0 - T_other)), where C and D count
    concordant and discordant pairs, N0 = n(n-1)/2, and T_* counts pairs tied in
    that list. When the denominator is 0 (every pair tied in one list), tau_b is
    1.0 if both lists give identical competition ranks and 0.0 otherwise.
    """
    if len(reference) != len(other):
        raise ValueError("score lists differ in length")
    n = len(reference)
    n0 = n * (n - 1) // 2
    concordant = discordant = tied_ref = tied_other = 0
    for i, j in combinations(range(n), 2):
        a = _sign(reference[i] - reference[j])
        b = _sign(other[i] - other[j])
        tied_ref += a == 0
        tied_other += b == 0
        if a * b > 0:
            concordant += 1
        elif a * b < 0:
            discordant += 1
    denominator_sq = (n0 - tied_ref) * (n0 - tied_other)
    if denominator_sq == 0:
        tau = 1.0 if competition_ranks(reference) == competition_ranks(other) else 0.0
    else:
        tau = (concordant - discordant) / math.sqrt(denominator_sq)
    return {
        "tau_b": tau,
        "concordant": concordant,
        "discordant": discordant,
        "tied_pairs_reference": tied_ref,
        "tied_pairs_other": tied_other,
        "pairs": n0,
    }


def strict_reversals(reference: Sequence[int], other: Sequence[int]) -> list[tuple[int, int]]:
    """Pairs strictly ordered one way in reference and strictly the other way in other.

    Each pair is returned as (higher in reference, lower in reference), in
    index order. Pairs moving into or out of a tie are not reversals.
    """
    pairs: list[tuple[int, int]] = []
    for i, j in combinations(range(len(reference)), 2):
        a = reference[i] - reference[j]
        b = other[i] - other[j]
        if (a > 0 and b < 0) or (a < 0 and b > 0):
            pairs.append((i, j) if a > 0 else (j, i))
    return pairs


def top_k_churn(reference_ranks: Sequence[int], other_ranks: Sequence[int], k: int = TOP_K) -> dict[str, Any]:
    """1 - |overlap| / max(|Top-k reference|, |Top-k other|), with the sets and cutoff ties."""
    ref = top_k(reference_ranks, k)
    oth = top_k(other_ranks, k)
    size = max(len(ref), len(oth))
    overlap = len(ref & oth)
    return {
        "churn": (1.0 - overlap / size) if size else 0.0,
        "overlap": overlap,
        "reference_size": len(ref),
        "other_size": len(oth),
        "cutoff_tie": len(oth) > k,
    }


def pareto_undominated(axis_scores: Sequence[Sequence[int]]) -> list[bool]:
    """True for each engine no other engine matches or beats on every axis while beating it on one."""
    flags: list[bool] = []
    for i, mine in enumerate(axis_scores):
        dominated = False
        for j, theirs in enumerate(axis_scores):
            if i == j:
                continue
            if all(t >= m for t, m in zip(theirs, mine)) and any(t > m for t, m in zip(theirs, mine)):
                dominated = True
                break
        flags.append(not dominated)
    return flags


# ---------------------------------------------------------------------------
# Simplex sweeps
# ---------------------------------------------------------------------------


def simplex_vectors(minimum: int, total: int = STEPS, parts: int = len(AXES)) -> list[tuple[int, ...]]:
    """Every integer weight vector with ``parts`` entries >= minimum summing to total, in lexicographic order."""
    out: list[tuple[int, ...]] = []

    def walk(prefix: tuple[int, ...], remaining: int, left: int) -> None:
        if left == 1:
            out.append((*prefix, remaining))
            return
        for w in range(minimum, remaining - minimum * (left - 1) + 1):
            walk((*prefix, w), remaining - w, left - 1)

    if total >= minimum * parts:
        walk((), total, parts)
    return out


def _rank_tuple_counts(axis_scores: Sequence[Sequence[int]], minimum: int) -> tuple[int, dict[tuple[int, ...], int]]:
    """Enumerate the 6-axis simplex at 5% steps; count how often each competition-rank tuple occurs.

    Equivalent to ranking ``weighted_scores(axis_scores, v)`` for every v in
    ``simplex_vectors(minimum)``, with partial integer sums carried down the
    loops. A rank tuple keeps the full weak order of the scores, so every
    per-engine and per-family statistic can be read from the counts.
    """
    if len(AXES) != 6:  # pragma: no cover - the loop nest below is written for six axes
        raise RuntimeError("simplex sweep expects six axes")
    n = len(axis_scores)
    columns = [tuple(scores[k] for scores in axis_scores) for k in range(6)]
    tables = [[tuple(w * x for x in column) for w in range(STEPS + 1)] for column in columns]
    t0, t1, t2, t3, t4, t5 = tables
    rank_values = range(n, 0, -1)
    counts: dict[tuple[int, ...], int] = defaultdict(int)
    total = 0
    m = minimum
    for w0 in range(m, STEPS - 5 * m + 1):
        p0 = t0[w0]
        r0 = STEPS - w0
        for w1 in range(m, r0 - 4 * m + 1):
            p1 = tuple(map(add, p0, t1[w1]))
            r1 = r0 - w1
            for w2 in range(m, r1 - 3 * m + 1):
                p2 = tuple(map(add, p1, t2[w2]))
                r2 = r1 - w2
                for w3 in range(m, r2 - 2 * m + 1):
                    p3 = tuple(map(add, p2, t3[w3]))
                    r3 = r2 - w3
                    for w4 in range(m, r3 - m + 1):
                        scores = list(map(add, map(add, p3, t4[w4]), t5[r3 - w4]))
                        by_value = dict(zip(sorted(scores), rank_values))
                        counts[tuple(map(by_value.__getitem__, scores))] += 1
                        total += 1
    return total, dict(counts)


def _share(count: int, total: int) -> float:
    return count / total if total else 0.0


def simplex_sweep(
    axis_scores: Sequence[Sequence[int]],
    engines: Sequence[str],
    *,
    minimum: int,
) -> dict[str, Any]:
    """Per-engine and per-family rank ranges and #1 / Top-3 shares over one simplex grid."""
    total, counts = _rank_tuple_counts(axis_scores, minimum)
    n = len(engines)
    per_engine: list[dict[str, Any]] = []
    for i, engine in enumerate(engines):
        seen = [key[i] for key in counts]
        rank1 = sum(c for key, c in counts.items() if key[i] == 1)
        top3 = sum(c for key, c in counts.items() if key[i] <= TOP_K)
        per_engine.append(
            {
                "engine": engine,
                "min_rank": min(seen) if seen else None,
                "max_rank": max(seen) if seen else None,
                "rank1_count": rank1,
                "top3_count": top3,
                "rank1_share": _share(rank1, total),
                "top3_share": _share(top3, total),
            }
        )

    families: dict[str, list[int]] = {}
    for i, engine in enumerate(engines):
        families.setdefault(family_of(engine), []).append(i)
    names = list(families)
    fam_stats = {name: {"rank1": 0, "top3": 0, "ranks": set()} for name in names}
    for key, c in counts.items():
        # A family scores as its best preset: the lowest row rank among its members.
        best = {name: min(key[i] for i in members) for name, members in families.items()}
        for name in names:
            rank = 1 + sum(1 for other in names if best[other] < best[name])
            stats = fam_stats[name]
            stats["ranks"].add(rank)
            if rank == 1:
                stats["rank1"] += c
            if rank <= TOP_K:
                stats["top3"] += c
    per_family = [
        {
            "family": name,
            "engines": [engines[i] for i in families[name]],
            "min_rank": min(fam_stats[name]["ranks"]) if fam_stats[name]["ranks"] else None,
            "max_rank": max(fam_stats[name]["ranks"]) if fam_stats[name]["ranks"] else None,
            "rank1_count": fam_stats[name]["rank1"],
            "top3_count": fam_stats[name]["top3"],
            "rank1_share": _share(fam_stats[name]["rank1"], total),
            "top3_share": _share(fam_stats[name]["top3"], total),
        }
        for name in names
    ]
    cutoff_ties = sum(c for key, c in counts.items() if sum(1 for r in key if r <= TOP_K) > TOP_K)
    return {
        "min_weight_steps": minimum,
        "weight_steps": STEPS,
        "vector_count": total,
        "distinct_rankings": len(counts),
        "top3_cutoff_tie_vectors": cutoff_ties,
        "engines": per_engine,
        "families": per_family,
        "engine_count": n,
    }


# ---------------------------------------------------------------------------
# Paired intervals (computed only for pairs that swap)
# ---------------------------------------------------------------------------


class _PairedIntervals:
    """Lazily computed, cached equal-weight paired 95% intervals between two full-thread reports."""

    def __init__(self, reports: Sequence[dict[str, Any]], thread_mode: str) -> None:
        self._reports = reports
        self._thread_mode = thread_mode
        self._cache: dict[tuple[int, int], list[float] | None] = {}

    def ci95(self, hi: int, lo: int) -> list[float] | None:
        """Interval of composite(hi) - composite(lo), or None when the two cannot be paired.

        They cannot be paired when either report's per-fixture rows are missing
        or incomplete (see eml_rows) or the two fixture id sets differ.
        """
        key = (hi, lo)
        if key not in self._cache:
            try:
                result = paired_headline_diff(
                    eml_rows(self._reports[hi]),
                    eml_rows(self._reports[lo]),
                    thread_mode=self._thread_mode,
                )
                self._cache[key] = [float(result["ci95"][0]), float(result["ci95"][1])]
            except (ValueError, RuntimeError, KeyError, TypeError):
                self._cache[key] = None
        return self._cache[key]

    def computed(self, engines: Sequence[str]) -> list[dict[str, Any]]:
        return [
            {"higher": engines[hi], "lower": engines[lo], "ci95": ci}
            for (hi, lo), ci in sorted(self._cache.items())
        ]


def _classify_swaps(
    pairs: Sequence[tuple[int, int]],
    engines: Sequence[str],
    intervals: _PairedIntervals,
) -> dict[str, list[list[str]]]:
    """Split swaps by whether the equal-weight paired 95% interval of the pair excludes 0."""
    out: dict[str, list[list[str]]] = {"significant": [], "indistinguishable": [], "unpaired": []}
    for hi, lo in pairs:
        ci = intervals.ci95(hi, lo)
        if ci is None:
            bucket = "unpaired"
        elif ci[0] > 0 or ci[1] < 0:
            bucket = "significant"
        else:
            bucket = "indistinguishable"
        out[bucket].append([engines[hi], engines[lo]])
    return out


# ---------------------------------------------------------------------------
# Profiles
# ---------------------------------------------------------------------------


def leave_one_out_profiles() -> list[tuple[str, tuple[int, ...]]]:
    """One profile per axis: that axis at 0%, the other five at 20% each (W = 20)."""
    profiles = []
    for k, axis in enumerate(AXES):
        weights = tuple(0 if i == k else STEPS // (len(AXES) - 1) for i in range(len(AXES)))
        profiles.append((f"Without {AXIS_LABELS[axis]}", weights))
    return profiles


def _profile_entry(
    name: str,
    kind: str,
    weights: tuple[int, ...],
    axis_scores: Sequence[Sequence[int]],
    base_scores: Sequence[int],
    base_ranks: Sequence[int],
    engines: Sequence[str],
    intervals: _PairedIntervals,
) -> dict[str, Any]:
    dots = weighted_scores(axis_scores, weights)
    ranks = competition_ranks(dots)
    reversals = strict_reversals(base_scores, dots)
    churn = top_k_churn(base_ranks, ranks)
    return {
        "name": name,
        "kind": kind,
        "weights": list(weights),
        "weight_total": sum(weights),
        "scores": {engine: display_score(dot, weights) for engine, dot in zip(engines, dots)},
        "integer_scores": {engine: dot for engine, dot in zip(engines, dots)},
        "ranks": {engine: rank for engine, rank in zip(engines, ranks)},
        "rank1": [engines[i] for i, r in enumerate(ranks) if r == 1],
        "top3": [engines[i] for i, r in enumerate(ranks) if r <= TOP_K],
        "kendall": kendall_tau_b(base_scores, dots),
        "top3_churn": churn,
        "reversals": {
            "count": len(reversals),
            "pairs": len(engines) * (len(engines) - 1) // 2,
            **_classify_swaps(reversals, engines, intervals),
        },
    }


# ---------------------------------------------------------------------------
# Thread separation weight
# ---------------------------------------------------------------------------


def thread_axis_at(report: dict[str, Any], sep_weight: float, *, attr_weight: float = THREAD_ATTR_WEIGHT) -> float | None:
    """Corpus-mean Thread score of a report recomputed from per-fixture components at ``sep_weight``.

    Mirrors the scorer: each applicable fixture is rounded to 4 decimals, the
    mean of applicable fixtures is rounded to 4 decimals, and fixtures without
    a Thread score are not applicable. A failed conversion that still carries
    a Thread score (``failed`` true, ``thread_fidelity`` not None, no turns)
    scores 0.0. Raises ValueError when the per-fixture rows are missing or do
    not cover every scored fixture (see eml_rows), or when a scored fixture
    lacks ``thread_turns``.
    """
    values: list[float] = []
    for row in eml_rows(report):
        if row.get("thread_fidelity") is None:
            continue
        if row.get("failed"):
            values.append(0.0)
            continue
        turns = row.get("thread_turns")
        if not isinstance(turns, list) or not turns:
            raise ValueError(
                f"{report.get('engine')}: fixture {row.get('id')} has a Thread score but no thread_turns "
                "components to recompute it from"
            )
        for turn in turns:
            if not isinstance(turn, dict):
                raise ValueError(
                    f"{report.get('engine')}: fixture {row.get('id')} has a malformed thread_turns entry"
                )
            for field, allowed in (("r", (0, 1)), ("a", (0, 1)), ("s", (0, 0.5, 1))):
                val = turn.get(field)
                if isinstance(val, bool) or not isinstance(val, (int, float)) or val not in allowed:
                    raise ValueError(
                        f"{report.get('engine')}: fixture {row.get('id')} has missing or invalid "
                        f"thread_turns.{field} ({val!r})"
                    )
        order = row.get("thread_order")
        if len(turns) >= 2:
            if isinstance(order, bool) or not isinstance(order, (int, float)) or not (0.0 <= order <= 1.0):
                raise ValueError(
                    f"{report.get('engine')}: fixture {row.get('id')} has missing or invalid "
                    f"thread_order ({order!r}) for a {len(turns)}-turn fixture"
                )
        elif order is not None and (
            isinstance(order, bool) or not isinstance(order, (int, float)) or not (0.0 <= order <= 1.0)
        ):
            raise ValueError(
                f"{report.get('engine')}: fixture {row.get('id')} has invalid thread_order ({order!r})"
            )
        score = thread_score_from_components(
            turns, order, sep_weight=sep_weight, attr_weight=attr_weight
        )
        values.append(round(score if score is not None else 0.0, 4))
    if not values:
        return None
    return round(sum(values) / len(values), 4)


def thread_separation_sensitivity(
    reports: Sequence[dict[str, Any]],
    axis_scores: Sequence[Sequence[int]],
    engines: Sequence[str],
    intervals: _PairedIntervals,
    weights: Sequence[float] = SEP_WEIGHTS,
) -> dict[str, Any]:
    """Recompute Thread and the equal-weight composite at each separation weight S; compare with the default."""
    thread_k = AXES.index("thread_fidelity")
    sweep = sorted(set(weights) | {THREAD_SEP_WEIGHT})
    by_weight: dict[float, dict[str, Any]] = {}
    for w in sweep:
        thread = [thread_axis_at(r, w) for r in reports]
        rows = [
            tuple(axis_int(t) if k == thread_k else s for k, s in enumerate(scores))
            for scores, t in zip(axis_scores, thread)
        ]
        dots = weighted_scores(rows, EQUAL_WEIGHTS)
        by_weight[w] = {"thread": thread, "dots": dots, "ranks": competition_ranks(dots)}
    reference = by_weight[THREAD_SEP_WEIGHT]
    stored = weighted_scores(axis_scores, EQUAL_WEIGHTS)
    entries = []
    for w in sweep:
        data = by_weight[w]
        reversals = strict_reversals(reference["dots"], data["dots"])
        entries.append(
            {
                "sep_weight": w,
                "attr_weight": THREAD_ATTR_WEIGHT,
                "is_default": w == THREAD_SEP_WEIGHT,
                "thread": {e: t for e, t in zip(engines, data["thread"])},
                "composite": {e: display_score(d, EQUAL_WEIGHTS) for e, d in zip(engines, data["dots"])},
                "ranks": {e: r for e, r in zip(engines, data["ranks"])},
                "kendall": kendall_tau_b(reference["dots"], data["dots"]),
                "top3_churn": top_k_churn(reference["ranks"], data["ranks"]),
                "reversals": {
                    "count": len(reversals),
                    "pairs": len(engines) * (len(engines) - 1) // 2,
                    **_classify_swaps(reversals, engines, intervals),
                },
            }
        )
    return {
        "available": True,
        "default_sep_weight": THREAD_SEP_WEIGHT,
        "reproduces_committed": list(reference["dots"]) == list(stored),
        "weights": entries,
    }


# ---------------------------------------------------------------------------
# Full analysis
# ---------------------------------------------------------------------------


def analyze(reports: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Run every stability analysis over the full-thread reports. See the module docstring for rules."""
    full = full_thread_reports(reports)
    engines = [str(r["engine"]) for r in full]
    axis_scores = [axis_ints(r) for r in full]
    base_scores = weighted_scores(axis_scores, EQUAL_WEIGHTS)
    base_ranks = competition_ranks(base_scores)
    pareto = pareto_undominated(axis_scores)
    intervals = _PairedIntervals(full, str(full[0].get("thread_mode", "full")))

    profiles = [
        _profile_entry(name, "named", w, axis_scores, base_scores, base_ranks, engines, intervals)
        for name, w in NAMED_PROFILES
    ] + [
        _profile_entry(name, "leave_one_axis_out", w, axis_scores, base_scores, base_ranks, engines, intervals)
        for name, w in leave_one_out_profiles()
    ]
    simplex = {key: simplex_sweep(axis_scores, engines, minimum=m) for key, m in SIMPLEX_GRIDS}
    try:
        thread = thread_separation_sensitivity(full, axis_scores, engines, intervals)
    except ValueError as exc:
        thread = {"available": False, "reason": str(exc), "default_sep_weight": THREAD_SEP_WEIGHT}

    return {
        "schema": SCHEMA,
        "corpus_sha256": str(full[0].get("corpus_sha256")),
        "axes": list(AXES),
        "scale": SCALE,
        "weight_steps": STEPS,
        "rules": {
            "integer_scores": (
                "axis = int(round(value * 10000)); None counts as 0 (as in the composite); "
                "weighted score = sum(w_k * axis_k), compared as integers"
            ),
            "ties": TIE_RULE,
            "reversals": REVERSAL_RULE,
            "top3_churn": CHURN_RULE,
            "significance": (
                "A swap is significant when the equal-weight paired 95% fixture-bootstrap interval "
                "(scorer.paired_headline_diff) of the pair excludes 0, indistinguishable when it includes 0."
            ),
        },
        "engines": [
            {
                "engine": engine,
                "display_name": str(r.get("display_name") or engine),
                "family": family_of(engine),
                "axis_scores_e4": list(scores),
                "equal_weight_integer": base,
                "equal_weight_score": display_score(base, EQUAL_WEIGHTS),
                "committed_composite": r["aggregates"].get("composite_score"),
                "equal_weight_rank": rank,
                "pareto_undominated": flag,
            }
            for engine, r, scores, base, rank, flag in zip(
                engines, full, axis_scores, base_scores, base_ranks, pareto
            )
        ],
        "profiles": profiles,
        "simplex": simplex,
        "thread_separation": thread,
        "paired_ci95": intervals.computed(engines),
    }


# ---------------------------------------------------------------------------
# Markdown
# ---------------------------------------------------------------------------


def _fmt_share(count: int, total: int) -> str:
    """Percent with one decimal from exact integers (round half up); never shows 0% or 100% for a near miss."""
    if total <= 0:
        return "n/a"
    if count == 0:
        return "0%"
    if count == total:
        return "100%"
    tenths = (count * 2000 + total) // (2 * total)
    if tenths == 0:
        return "<0.1%"
    if tenths >= 1000:
        return ">99.9%"
    return f"{tenths // 10}.{tenths % 10}%"


def _fmt_range(lo: int | None, hi: int | None) -> str:
    if lo is None or hi is None:
        return "n/a"
    return f"{lo}" if lo == hi else f"{lo}–{hi}"


def _fmt_weights(weights: Sequence[int]) -> str:
    total = sum(weights)
    if len(set(weights)) == 1:
        return "equal (1/6 each)"
    if 100 % total == 0:
        return "/".join(str(w * (100 // total)) for w in weights)
    return "/".join(f"{w}/{total}" for w in weights)  # pragma: no cover - every profile uses W = 20


def _cell(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|")


def _swap_list(pairs: Sequence[Sequence[str]], names: dict[str, str], mark: str = "") -> str:
    """Named swaps grouped by the row that was higher: 'A ↔ B, C; D ↔ E', each lower row carrying mark."""
    if not pairs:
        return "—"
    groups: dict[str, list[str]] = {}
    for higher, lower in pairs:
        groups.setdefault(higher, []).append(lower)
    return "; ".join(
        f"{_cell(names[higher])} ↔ " + ", ".join(f"{_cell(names[lower])}{mark}" for lower in lowers)
        for higher, lowers in groups.items()
    )


def _fmt_thread(value: float | None) -> str:
    """Three decimals, except that a value below 1 is never printed as 1.000."""
    if value is None:
        return "n/a"
    text = f"{value:.3f}"
    return ">0.999" if text == "1.000" and value < 1.0 else text


def stability_markdown_lines(analysis: dict[str, Any]) -> list[str]:
    """The Rank Stability section, as Markdown lines (no leading or trailing blank line)."""
    engines = [e["engine"] for e in analysis["engines"]]
    names = {e["engine"]: str(e["display_name"]) for e in analysis["engines"]}
    n = len(engines)
    pairs = n * (n - 1) // 2
    interior = analysis["simplex"]["interior"]
    closed = analysis["simplex"]["closed"]
    family_of_engine = {e["engine"]: e["family"] for e in analysis["engines"]}
    interior_family = {f["family"]: f for f in interior["families"]}
    duplicated = [f for f in interior["families"] if len(f["engines"]) > 1]

    lines = [
        "### Rank Stability Under Other Weightings",
        "",
        "_The composite above weights the six axes equally. These tables re-rank the full-thread rows under other "
        "weightings, from the committed axis scores, so they show which positions depend on that choice. Axis scores "
        "are compared as exact integers in ten-thousandths (an axis with no score counts as 0, as in the composite). "
        "Ranks use competition ranking (1, 2, 2, 4): tied rows share the better rank, and Top 3 means rank 3 or "
        "better, so a tie at the cutoff can hold more than three rows._",
        "",
        f"**Every weighting in 5% steps.** Interior: all {interior['vector_count']:,} weightings that give every axis "
        f"at least 5%. Closed: all {closed['vector_count']:,} weightings, including those that set an axis to 0%.",
        "",
    ]
    family_head = "Interior Top 3, families counted once" if duplicated else None
    head = "| Engine | Rank at equal weights | Pareto-undominated | Interior rank range | Interior #1 / Top 3 "
    sep = "| --- | ---: | :---: | ---: | ---: "
    if family_head:
        head += f"| {family_head} "
        sep += "| ---: "
    head += "| Closed rank range | Closed #1 / Top 3 |"
    sep += "| ---: | ---: |"
    lines += [head, sep]
    for i, entry in enumerate(analysis["engines"]):
        engine = entry["engine"]
        inner = interior["engines"][i]
        outer = closed["engines"][i]
        row = (
            f"| {_cell(names[engine])} | {entry['equal_weight_rank']} "
            f"| {'yes' if entry['pareto_undominated'] else 'no'} "
            f"| {_fmt_range(inner['min_rank'], inner['max_rank'])} "
            f"| {_fmt_share(inner['rank1_count'], interior['vector_count'])} / "
            f"{_fmt_share(inner['top3_count'], interior['vector_count'])} "
        )
        if family_head:
            fam = interior_family[family_of_engine[engine]]
            mark = " ‡" if len(fam["engines"]) > 1 else ""
            row += f"| {_fmt_share(fam['top3_count'], interior['vector_count'])}{mark} "
        row += (
            f"| {_fmt_range(outer['min_rank'], outer['max_rank'])} "
            f"| {_fmt_share(outer['rank1_count'], closed['vector_count'])} / "
            f"{_fmt_share(outer['top3_count'], closed['vector_count'])} |"
        )
        lines.append(row)
    notes = [
        "Pareto-undominated: no other row scores at least as high on every axis and higher on one. "
        "A dominated row cannot rank #1 at any interior weighting.",
        "#1 and Top 3 count tied positions for every row in the tie.",
    ]
    for fam in duplicated:
        listed = " and ".join(names[e] for e in fam["engines"])
        notes.append(
            f"‡ {listed} are presets of one engine. Counting the family once (its better preset at each "
            f"weighting), {fam['family']} is #1 at {_fmt_share(fam['rank1_count'], interior['vector_count'])} and "
            f"in the Top 3 at {_fmt_share(fam['top3_count'], interior['vector_count'])} of interior weightings; "
            "the other rows' Top 3 shares rise in that column because the family holds one place, not two."
        )
    cutoff = [
        f"{label} {grid['top3_cutoff_tie_vectors']:,}"
        for label, grid in (("interior", interior), ("closed", closed))
        if grid["top3_cutoff_tie_vectors"]
    ]
    if cutoff:
        notes.append("Weightings with a tie across the rank-3 cutoff: " + ", ".join(cutoff) + ".")
    lines += ["", "_" + " ".join(notes) + "_"]

    lines += [
        "",
        "**Workload profiles and leave-one-axis-out.** Weights are listed as MIME Clean / Content / Structure / "
        f"Thread / Noise Suppr. / Safety, in percent. Each profile is compared with the equal-weight ranking over all "
        f"{pairs} pairs of rows.",
        "",
        "| Profile | Weights (%) | #1 | Kendall τ-b | Top-3 churn | Strict reversals "
        "| Swaps of resolved gaps | Swaps of unresolved gaps (†) |",
        "| --- | --- | --- | ---: | ---: | ---: | --- | --- |",
    ]
    equal_weights = list(EQUAL_WEIGHTS)
    named_clean = {tuple(p["weights"]): p["name"] for p in analysis["profiles"] if p["kind"] == "named"}
    for profile in analysis["profiles"]:
        label = profile["name"]
        if profile["kind"] == "leave_one_axis_out" and tuple(profile["weights"]) in named_clean:
            label += f", same as {named_clean[tuple(profile['weights'])]}"
        rev = profile["reversals"]
        if profile["weights"] == equal_weights:
            lines.append(
                f"| {_cell(label)} | {_fmt_weights(profile['weights'])} "
                f"| {', '.join(_cell(names[e]) for e in profile['rank1'])} | reference | reference | reference "
                "| — | — |"
            )
            continue
        churn = profile["top3_churn"]
        churn_text = f"{churn['churn']:.2f}" + (" (tie at cutoff)" if churn["cutoff_tie"] else "")
        unresolved_parts = [
            p
            for p in (
                _swap_list(rev["indistinguishable"], names) if rev["indistinguishable"] else "",
                ("not pairable: " + _swap_list(rev["unpaired"], names)) if rev["unpaired"] else "",
            )
            if p
        ]
        unresolved = "; ".join(unresolved_parts) if unresolved_parts else "—"
        lines.append(
            f"| {_cell(label)} | {_fmt_weights(profile['weights'])} "
            f"| {', '.join(_cell(names[e]) for e in profile['rank1'])} "
            f"| {profile['kendall']['tau_b']:.3f} | {churn_text} | {rev['count']} of {rev['pairs']} "
            f"| {_swap_list(rev['significant'], names)} | {unresolved} |"
        )
    lines += [
        "",
        "_Kendall τ-b is tie-adjusted (1 = same order, -1 = reversed). Top-3 churn is 1 minus the share of the "
        "equal-weight Top 3 still in the profile's Top 3 (sets compared by size of the larger). A strict reversal "
        "is a pair ordered one way at equal weights and the other way under the profile; a pair that only enters or "
        "leaves a tie is not counted. Swaps are listed as higher row at equal weights ↔ the rows that overtake it. "
        "A swap of a resolved gap overturns a pair whose equal-weight paired 95% interval (the fixture bootstrap of "
        "the paired-difference table) excludes 0. † The interval includes 0: the pair was already indistinguishable "
        "at equal weights._",
    ]

    thread = analysis["thread_separation"]
    lines += ["", "**Thread separation weight.** "]
    if not thread.get("available"):
        lines[-1] += f"_Not computed: {_cell(str(thread.get('reason', 'components unavailable')))}._"
        return lines
    default = thread["default_sep_weight"]
    entries = thread["weights"]
    lines[-1] += (
        f"Each Thread turn scores r × ((1 − {THREAD_ATTR_WEIGHT:.2f} − S) + {THREAD_ATTR_WEIGHT:.2f} × a + S × s); "
        f"the scored default is S = {default:.2f}. "
        "Recomputing Thread from the per-turn components in each report at other values of S, with the other five "
        "axes unchanged, gives these Thread scores and equal-weight ranks."
    )
    lines += [
        "",
        "| Engine | " + " | ".join(
            f"S = {e['sep_weight']:.2f}" + (" (scored)" if e["is_default"] else "") for e in entries
        ) + " |",
        "| --- |" + " ---: |" * len(entries),
    ]
    for engine in engines:
        cells = []
        for e in entries:
            cells.append(f"{_fmt_thread(e['thread'][engine])} (#{e['ranks'][engine]})")
        lines.append(f"| {_cell(names[engine])} | " + " | ".join(cells) + " |")
    lines.append(
        f"| Kendall τ-b vs S = {default:.2f} | "
        + " | ".join("—" if e["is_default"] else f"{e['kendall']['tau_b']:.3f}" for e in entries)
        + " |"
    )
    swap_cells = []
    for e in entries:
        if e["is_default"]:
            swap_cells.append("—")
            continue
        rev = e["reversals"]
        if not rev["count"]:
            swap_cells.append("none")
            continue
        parts = [p for p in (
            _swap_list(rev["significant"], names) if rev["significant"] else "",
            _swap_list(rev["indistinguishable"], names, " †") if rev["indistinguishable"] else "",
            ("not pairable: " + _swap_list(rev["unpaired"], names)) if rev["unpaired"] else "",
        ) if p]
        swap_cells.append("; ".join(parts))
    lines.append(f"| Rank swaps vs S = {default:.2f} | " + " | ".join(swap_cells) + " |")
    note = "Cells show the corpus-mean Thread score and, in parentheses, the row's equal-weight composite rank."
    if not thread["reproduces_committed"]:
        note += " **At the scored default the recomputed composites differ from the committed ones.**"
    lines += ["", f"_{note} † as above._"]
    return lines


def render_stability_markdown(reports: Sequence[dict[str, Any]]) -> str:
    """The Rank Stability Markdown section for these reports; raises ValueError when they are not comparable."""
    return "\n".join(stability_markdown_lines(analyze(reports))) + "\n"
