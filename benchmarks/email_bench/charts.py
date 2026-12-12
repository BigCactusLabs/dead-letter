"""Pure-Python SVG chart and Markdown scorecard generator."""

from __future__ import annotations

from html import escape
import json
import math
from pathlib import Path
from typing import Any

from .scorer import paired_headline_diff
from .sensitivity import (
    comparable as _stability_comparable,
    eml_rows,
    render_stability_markdown,
    scorer_version_of,
)

AXES: tuple[tuple[str, str, str], ...] = (
    ("mime_clean", "MIME Clean", "#0284c7"),
    ("content_recall", "Content Recall", "#0d9488"),
    ("structure_fidelity", "Structure", "#4f46e5"),
    ("thread_fidelity", "Thread Fidelity", "#7c3aed"),
    ("noise_suppression", "Noise Suppr.", "#d97706"),
    ("safety_score", "Safety (Harmonic)", "#059669"),
)

def load_results(results_dir: Path) -> list[dict[str, Any]]:
    """Load and deterministically sort all engine JSON reports in ``results_dir``."""
    reports: list[dict[str, Any]] = []
    if not results_dir.exists():
        return reports
    for path in sorted(results_dir.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and "aggregates" in data and "engine" in data:
            reports.append(data)
    reports.sort(
        key=lambda r: (
            1 if r.get("thread_mode") == "latest" else 0,
            -(
                r["aggregates"].get("composite_score")
                if r["aggregates"].get("composite_score") is not None
                else (r["aggregates"].get("latest_5axis_score") or 0.0)
            ),
            r.get("engine", ""),
        )
    )
    return reports


def _fmt_score(value: float | None, *, fallback: str = "n/a", digits: int = 2) -> str:
    if value is None:
        return fallback
    return f"{value:.{digits}f}"


def _fmt_pct(value: float | None, *, fallback: str = "n/a") -> str:
    if value is None:
        return fallback
    return f"{value * 100:.1f}%"


def _fmt_int(value: int | float | None, *, fallback: str = "n/a") -> str:
    if value is None:
        return fallback
    if isinstance(value, float) and not value.is_integer():
        return f"{value:,.1f}"
    return f"{int(value):,}"


def _eml_count_label(reports: list[dict[str, Any]]) -> str:
    counts = sorted(
        {
            int(c)
            for r in reports
            if isinstance((c := r.get("aggregates", {}).get("eml_count")), int) and c > 0
        }
    )
    if len(counts) == 1:
        return str(counts[0])
    if counts:
        return f"{counts[0]}–{counts[-1]}"
    return "0"


def _fmt_unit(value: float | None, *, fallback: str = "n/a") -> str:
    """Two decimals, except that a value below 1 is never printed as 1.00."""
    if value is None:
        return fallback
    text = f"{value:.2f}"
    if text == "1.00" and value < 1.0:
        three = f"{value:.3f}"
        return three if three != "1.000" else ">0.999"
    return text


def _fmt_ci(report: dict[str, Any]) -> str:
    ci = _ci_of(report)
    if ci is None:
        return ""
    return f" ({ci[0]:.2f}–{ci[1]:.2f})"


def _run_date(report: dict[str, Any]) -> str:
    stamp = str(report.get("timestamp_utc") or "")
    return stamp[:10] if stamp else "n/a"


def _score_row(report: dict[str, Any]) -> str:
    agg = report["aggregates"]
    latest = report.get("thread_mode") == "latest"
    thread = "n/a (latest)" if latest else _fmt_unit(agg.get("thread_fidelity"))
    return (
        f"| {report['display_name']} "
        f"| {_fmt_unit(agg.get('mime_clean'))} "
        f"| {_fmt_unit(agg.get('content_recall'))} "
        f"| {_fmt_unit(agg.get('structure_fidelity'))} "
        f"| {thread} "
        f"| {_fmt_unit(agg.get('noise_suppression'))} "
        f"| {_fmt_unit(agg.get('safety_score'))} "
        f"| **{_fmt_score(headline_of(report), digits=3)}**{_fmt_ci(report)} |"
    )


def _paired_cell(report: dict[str, Any], ref: dict[str, Any], thread_mode: str) -> str | None:
    """'diff (lo to hi)' for report minus ref, with a dagger when the interval includes 0.

    None when the two reports cannot be paired: different corpus hashes (the
    fixture ids can match while a message or its expected facts changed),
    different scorer versions (absent means "1"), per-fixture rows that are
    missing or do not cover every scored fixture, or different fixture ids.
    """
    sha = report.get("corpus_sha256")
    ref_sha = ref.get("corpus_sha256")
    if (
        not isinstance(sha, str)
        or not isinstance(ref_sha, str)
        or not sha.strip()
        or sha.strip() != ref_sha.strip()
    ):
        return None
    if scorer_version_of(report) != scorer_version_of(ref):
        return None
    try:
        result = paired_headline_diff(eml_rows(report), eml_rows(ref), thread_mode=thread_mode)
    except (ValueError, RuntimeError, KeyError, TypeError):
        return None
    lo, hi = result["ci95"]
    mark = "" if (lo > 0 or hi < 0) else " †"
    return f"{result['diff']:+.3f} ({lo:+.3f} to {hi:+.3f}){mark}"


def _paired_difference_lines(full_reports: list[dict[str, Any]]) -> list[str]:
    """Paired bootstrap differences: every full-thread row against the top row and the row above it."""
    if len(full_reports) < 2:
        return []
    top = full_reports[0]
    thread_mode = str(top.get("thread_mode", "full"))
    lines = [
        "",
        "### Are The Rank Gaps Real? (Paired Bootstrap Over Fixtures)",
        "",
        f"| Engine | Composite | Difference from {top['display_name']} (95% interval) "
        "| Difference from the row above (95% interval) |",
        "| --- | ---: | ---: | ---: |",
    ]
    wrote = False
    for index, other in enumerate(full_reports[1:], start=1):
        vs_top = _paired_cell(other, top, thread_mode)
        vs_above = _paired_cell(other, full_reports[index - 1], thread_mode)
        if vs_top is None and vs_above is None:
            continue
        lines.append(
            f"| {other['display_name']} | {_fmt_score(headline_of(other), digits=3)} "
            f"| {vs_top or 'n/a'} | {vs_above or 'n/a'} |"
        )
        wrote = True
    if not wrote:
        return []
    lines += [
        "",
        "_† The interval includes 0: on this corpus the two rows are not distinguishable. Both engines are scored "
        "on the same resampled fixtures in every resample._",
    ]
    return lines


_LEADER_MEASURES: tuple[tuple[str, str, bool, str], ...] = (
    # (aggregate key, label, higher_is_better, format)
    ("mime_clean", "MIME clean", True, "unit"),
    ("content_recall", "Content recall", True, "unit"),
    ("structure_fidelity", "Structure", True, "unit"),
    ("thread_fidelity", "Thread", True, "unit"),
    ("noise_suppression", "Noise suppression", True, "unit"),
    ("safety_score", "Safety", True, "unit"),
    ("hidden_block_rate", "Hidden text blocked", True, "pct"),
    ("benign_retention_rate", "Benign controls kept", True, "pct"),
    ("table_fidelity", "Table fidelity", True, "unit"),
    ("median_tokens_o200k", "Median tokens per message (fewest)", False, "int"),
    ("tokens_per_recalled_fact", "Tokens per recalled fact (fewest)", False, "float"),
    ("median_ms", "Median latency in ms (lowest)", False, "float"),
)


def _leader_lines(reports: list[dict[str, Any]]) -> list[str]:
    """Which full-thread engines hold the best value on each measure, ties included.

    Latest-message rows are left out: they skip the thread-attribution check
    and emit fewer tokens by design, so their values are not comparable.
    """
    reports = [r for r in reports if r.get("thread_mode") != "latest"]
    if not reports:
        return []
    lines = [
        "",
        "### Best Value On Each Measure (Full-Thread Rows)",
        "",
        "| Measure | Best | Engines |",
        "| --- | ---: | --- |",
    ]
    for key, label, higher, kind in _LEADER_MEASURES:
        pairs = [(r, r["aggregates"].get(key)) for r in reports]
        scored = [(r, float(v)) for r, v in pairs if isinstance(v, (int, float))]
        if not scored:
            continue
        best = max(v for _r, v in scored) if higher else min(v for _r, v in scored)
        holders = [str(r["display_name"]) for r, v in scored if abs(v - best) < 5e-4]
        shown = {
            "unit": _fmt_unit(best),
            "pct": _fmt_pct(best),
            "int": _fmt_int(best),
            "float": f"{best:.1f}",
        }[kind]
        names = ", ".join(holders) if len(holders) <= 4 else f"{len(holders)} of {len(scored)} engines tied"
        lines.append(f"| {label} | {shown} | {names} |")
    return lines


_MISS_LABELS: dict[str, str] = {
    "content": "visible fact",
    "thread_facts": "quoted-turn fact",
    "thread_speakers": "speaker attribution",
    "links": "link",
    "table_rows": "table row",
    "attachments": "attachment name",
    "calendar": "calendar fact",
    "noise_kept": "noise kept",
    "hidden_leaked": "hidden text leaked",
    "benign_dropped": "benign control dropped",
    "headers": "header value",
    "gates": "credit withheld by gate",
}


def _miss_cell(item: str, limit: int = 70) -> str:
    """A planted string made safe for a Markdown table cell."""
    text = " ".join(str(item).split()).replace("`", "'").replace("|", "\\|")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _thread_loss_parts(row: dict[str, Any]) -> list[str]:
    """Thread credit a fixture row lost to turn separation or order, which its misses do not list.

    Missed facts and speakers are already in misses; this names recovered turns
    whose boundary earned less than full credit and an order score below 1.
    """
    fidelity = row.get("thread_fidelity")
    if isinstance(fidelity, bool) or not isinstance(fidelity, (int, float)) or not (0.0 <= fidelity < 1.0):
        return []
    parts: list[str] = []
    turns = row.get("thread_turns")
    if not isinstance(turns, list):
        turns = []
    lost = sum(
        1
        for turn in turns
        if isinstance(turn, dict)
        and not isinstance(turn.get("r"), bool)
        and turn.get("r") == 1
        and not isinstance(turn.get("s"), bool)
        and isinstance(turn.get("s"), (int, float))
        and turn.get("s") in (0, 0.5)
    )
    if lost:
        parts.append(f"thread separation: {lost} turn{'' if lost == 1 else 's'} lost boundary credit")
    order = row.get("thread_order")
    if not isinstance(order, bool) and isinstance(order, (int, float)) and 0.0 <= order < 1.0:
        parts.append(f"thread order: credit {_fmt_unit(order)}")
    if parts:
        parts[-1] += f" (thread {_fmt_unit(fidelity)})"
    return parts


def _publisher_miss_lines(reports: list[dict[str, Any]]) -> list[str]:
    """Fixtures on which the benchmark authors' own engine lost credit.

    Built from each row's misses plus the Thread separation and order credit it
    lost (see _thread_loss_parts).
    """
    publisher = [r for r in reports if _is_publisher(r)]
    # One entry per fixture and distinct set of misses, so a miss is only ever
    # listed beside the rows that made it.
    by_fixture: dict[str, dict[str, dict[str, Any]]] = {}
    for report in publisher:
        fixtures = report.get("fixtures")
        eml_list = fixtures.get("eml") if isinstance(fixtures, dict) else None
        if not isinstance(eml_list, list):
            continue
        display_name = str(report.get("display_name") or report.get("engine") or "")
        for row in eml_list:
            if not isinstance(row, dict) or not row.get("id"):
                continue
            raw_misses = row.get("misses")
            misses = (
                {k: v for k, v in raw_misses.items() if isinstance(v, list) and v}
                if isinstance(raw_misses, dict)
                else {}
            )
            thread_parts = _thread_loss_parts(row)
            if not misses and not thread_parts:
                continue
            signature = json.dumps([misses, thread_parts], sort_keys=True, ensure_ascii=False)
            entry = by_fixture.setdefault(str(row["id"]), {}).setdefault(
                signature, {"rows": [], "kinds": misses, "thread": thread_parts}
            )
            entry["rows"].append(display_name)
    if not by_fixture:
        return []
    lines = [
        "",
        f"### Where {PUBLISHER_ENGINE_PREFIX} Loses Credit",
        "",
        "| Fixture | What was missed | Rows affected |",
        "| --- | --- | --- |",
    ]
    for fixture_id, entries in by_fixture.items():
        for entry in entries.values():
            what = "; ".join(
                [
                    f"{_MISS_LABELS.get(kind, kind)}: " + ", ".join(f"`{_miss_cell(item)}`" for item in items)
                    for kind, items in entry["kinds"].items()
                ]
                + entry["thread"]
            )
            rows = "all" if len(entry["rows"]) == len(publisher) else ", ".join(entry["rows"])
            lines.append(f"| `{fixture_id}` | {what} | {rows} |")
    return lines


def _provenance_lines(reports: list[dict[str, Any]]) -> list[str]:
    """One generated line naming the corpus, tokenizer and platforms behind the tables."""
    shas = sorted({str(r.get("corpus_sha256")) for r in reports if r.get("corpus_sha256")})
    tokenizers = sorted({str(r.get("tokenizer")) for r in reports if r.get("tokenizer")})
    platforms = sorted({str(r.get("platform")) for r in reports if r.get("platform")})
    mbox_counts = sorted({int(c) for r in reports if isinstance((c := r["aggregates"].get("mbox_count")), int)})
    if len(shas) == 1:
        corpus = f"corpus `sha256:{shas[0][:12]}…`"
    else:
        corpus = "**reports come from different corpora and are not comparable** (" + ", ".join(
            f"`{s[:12]}…`" for s in shas
        ) + ")"
    counts = f"{_eml_count_label(reports)} `.eml`"
    if len(mbox_counts) == 1:
        counts += f" + {mbox_counts[0]} `.mbox`"
    return [
        "",
        f"_Generated from `results/*.json`: {counts}, {corpus}; tokenizer {', '.join(tokenizers) or 'n/a'}; "
        f"platform {', '.join(platforms) or 'n/a'}._",
    ]


def render_markdown_tables(reports: list[dict[str, Any]]) -> str:
    """Render the Markdown scorecard block from engine reports."""
    if not reports:
        return "_No benchmark results found._\n"

    eml_label = _eml_count_label(reports)
    full_reports = [r for r in reports if r.get("thread_mode") != "latest"]
    latest_reports = [r for r in reports if r.get("thread_mode") == "latest"]
    has_ci = any(_ci_of(r) for r in reports)
    headline_head = "Composite (95% interval)" if has_ci else "Composite"

    lines: list[str] = []
    if full_reports:
        lines.extend([
            f"### Core 6-Axis Scorecard (Full-Thread Mode, {eml_label} `.eml` fixtures)",
            "",
            f"| Engine | MIME Clean | Content | Structure | Thread | Noise Suppr. | Safety | {headline_head} |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ])
        lines.extend(_score_row(r) for r in full_reports)

    if latest_reports:
        if lines:
            lines.append("")
        latest_head = "5-Axis Score (95% interval)" if has_ci else "5-Axis Score"
        lines.extend([
            "### Latest-Message-Only Mode (Prior Quoted Turns Intentionally Stripped)",
            "",
            f"| Engine | MIME Clean | Content | Structure | Thread | Noise Suppr. | Safety | {latest_head} |",
            "| --- | ---: | ---: | ---: | :---: | ---: | ---: | ---: |",
        ])
        lines.extend(_score_row(r) for r in latest_reports)
        lines.extend([
            "",
            "_Latest-message mode omits quoted prior turns on purpose, so Thread is not scored "
            "and the 5-axis score is not comparable with the 6-axis composite above._",
        ])

    lines.extend(_paired_difference_lines(full_reports))
    # Rank stability needs two or more full-thread rows from one corpus; otherwise it is left out.
    if _stability_comparable(full_reports):
        lines.append("")
        lines.extend(render_stability_markdown(full_reports).rstrip("\n").split("\n"))

    lines.extend([
        "",
        "### Engines As Tested",
        "",
        "| Engine | Version | License | Options the adapter passes | Run date (UTC) | Python |",
        "| --- | --- | --- | --- | --- | --- |",
    ])
    for r in reports:
        lines.append(
            f"| {r['display_name']} | `{r['engine_version']}` | {r['license']} "
            f"| {r.get('config') or 'not recorded'} | {_run_date(r)} | {r.get('python_version', 'n/a')} |"
        )

    repeats = sorted({
        int(rep)
        for r in reports
        if isinstance((rep := (r.get("latency") or {}).get("repeat")), int)
    })
    latency_head = "Median ms"
    if len(repeats) == 1:
        latency_head = f"Median ms (median of {repeats[0]} timed runs after a warm-up)"
    lines.extend([
        "",
        "### Safety Breakdown, MBOX, Tables & Token Efficiency",
        "",
        "| Engine | Hidden Blocked | Benign Kept | Table Fidelity | MBOX Native | MBOX Splitter "
        f"| Median Tokens (`o200k`) | Tok/Fact | {latency_head} | Failed |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for r in reports:
        agg = r["aggregates"]
        mbox_native = (
            _fmt_score(agg.get("mbox_native"))
            if r.get("supports_native_mbox")
            else "unsupported"
        )
        mbox_split = _fmt_score(agg.get("mbox_via_splitter"), fallback="—")
        tok_fact = (
            f"{agg['tokens_per_recalled_fact']:.1f}"
            if agg.get("tokens_per_recalled_fact") is not None
            else "n/a"
        )
        lat = f"{agg['median_ms']:.1f}" if agg.get("median_ms") is not None else "n/a"
        lines.append(
            f"| {r['display_name']} "
            f"| {_fmt_pct(agg.get('hidden_block_rate'))} "
            f"| {_fmt_pct(agg.get('benign_retention_rate'))} "
            f"| {_fmt_score(agg.get('table_fidelity'))} "
            f"| {mbox_native} "
            f"| {mbox_split} "
            f"| {_fmt_int(agg.get('median_tokens_o200k'))} "
            f"| {tok_fact} "
            f"| {lat} "
            f"| {agg.get('failed_count', 0)} |"
        )

    lines.extend(_leader_lines(reports))
    lines.extend(_publisher_miss_lines(reports))
    lines.extend(_provenance_lines(reports))
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# SVG charts
# ---------------------------------------------------------------------------

#: Engines published by the people who publish this benchmark. Charts mark them
#: so a reader can see which rows are the authors' own.
PUBLISHER_ENGINE_PREFIX = "dead-letter"

# One-hue sequential ramp, light to dark (13 steps).
_RAMP: tuple[str, ...] = (
    "#cce3fd", "#b6d5f8", "#9dc8f7", "#84b9f3", "#6aabf1", "#519ced", "#338ced",
    "#257de0", "#2370cd", "#1b64be", "#1757ac", "#0f4a96", "#0e3d7e",
)

THEMES: dict[str, dict[str, Any]] = {
    "light": {
        "surface": "#ffffff",
        "ink": "#191919",
        "ink2": "#666666",
        "grid": "#e7e7e7",
        "axis": "#c2c2c2",
        "publisher": "#f47230",
        "other": "#8a8a8a",
        "na": "#f3f3f3",
        # More is darker on a light surface.
        "ramp": _RAMP,
    },
    "dark": {
        "surface": "#0d1117",
        "ink": "#e6edf3",
        "ink2": "#8b949e",
        "grid": "#21262d",
        "axis": "#30363d",
        "publisher": "#e76624",
        "other": "#8b949e",
        "na": "#161b22",
        # On a dark surface the low end recedes into the surface instead.
        "ramp": tuple(reversed(_RAMP[2:])),
    },
}

#: Column headers short enough for a matrix cell.
_CHART_AXIS_LABELS: dict[str, str] = {
    "mime_clean": "MIME clean",
    "content_recall": "Content",
    "structure_fidelity": "Structure",
    "thread_fidelity": "Thread",
    "noise_suppression": "Noise",
    "safety_score": "Safety",
}

_SANS = "system-ui, -apple-system, 'Segoe UI', Helvetica, Arial, sans-serif"


def _text_w(text: str, size: float, *, bold: bool = False) -> float:
    """Estimate rendered text width without font metrics (errs slightly wide)."""
    units = 0.0
    for ch in text:
        if ch in " .,:;|!'ilIjtf()[]":
            units += 0.30
        elif ch in "mwMW@%":
            units += 0.88
        elif ch in "-–·/":
            units += 0.42
        elif ch.isupper():
            units += 0.68
        elif ch.isdigit():
            units += 0.58
        else:
            units += 0.55
    return units * size * (1.04 if bold else 0.98)


def _luminance(hex_color: str) -> float:
    def channel(c: int) -> float:
        s = c / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = (int(hex_color[i : i + 2], 16) for i in (1, 3, 5))
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def _ink_on(fill: str) -> str:
    """White or near-black, whichever contrasts more with the fill."""
    lum = _luminance(fill)
    return "#ffffff" if (1.05 / (lum + 0.05)) >= ((lum + 0.05) / 0.05) else "#0b0b0b"


def _ramp_color(value: float, theme: dict[str, Any]) -> str:
    ramp = theme["ramp"]
    clamped = max(0.0, min(1.0, value))
    return ramp[round(clamped * (len(ramp) - 1))]


def _text(
    x: float,
    y: float,
    content: str,
    *,
    size: float,
    fill: str,
    anchor: str = "start",
    weight: int = 400,
    tabular: bool = False,
) -> str:
    style = ' style="font-variant-numeric: tabular-nums"' if tabular else ""
    return (
        f'<text x="{x:.1f}" y="{y:.1f}" font-family="{_SANS}" font-size="{size:g}" '
        f'font-weight="{weight}" text-anchor="{anchor}" fill="{fill}"{style}>{escape(content)}</text>'
    )


def _svg_open(width: int, height: int, theme: dict[str, Any], label: str) -> list[str]:
    return [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-label="{escape(label)}">',
        f'<rect x="0" y="0" width="{width}" height="{height}" rx="8" fill="{theme["surface"]}"/>',
    ]


def _is_publisher(report: dict[str, Any]) -> bool:
    return str(report.get("engine", "")).startswith(PUBLISHER_ENGINE_PREFIX)


def headline_of(report: dict[str, Any]) -> float | None:
    """The score an engine is ranked by: 6-axis composite, or 5-axis for latest mode."""
    agg = report["aggregates"]
    if report.get("thread_mode") == "latest":
        return agg.get("latest_5axis_score")
    return agg.get("composite_score")


def _ci_of(report: dict[str, Any]) -> tuple[float, float] | None:
    ci = report["aggregates"].get("headline_ci95")
    if isinstance(ci, (list, tuple)) and len(ci) == 2 and all(isinstance(v, (int, float)) for v in ci):
        return float(ci[0]), float(ci[1])
    return None


def _legend(parts: list[str], x: float, y: float, theme: dict[str, Any], reports: list[dict[str, Any]]) -> float:
    """Draw the engine-identity legend; return the x where it ends."""
    entries: list[tuple[str, str]] = []
    if any(_is_publisher(r) for r in reports):
        entries.append((theme["publisher"], "dead-letter, published by this benchmark's authors"))
    if any(not _is_publisher(r) for r in reports):
        entries.append((theme["other"], "other engines"))
    for color, label in entries:
        parts.append(f'<circle cx="{x + 5:.1f}" cy="{y - 4:.1f}" r="5" fill="{color}"/>')
        parts.append(_text(x + 16, y, label, size=12, fill=theme["ink2"]))
        x += 16 + _text_w(label, 12) + 22
    return x


def generate_scorecard_svg(reports: list[dict[str, Any]], *, theme: str = "light") -> str:
    """Engines x axes score matrix, with the headline score and its 95% interval."""
    t = THEMES[theme]
    width = 960
    pad = 24
    cell_w, cell_h, gap = 64, 30, 3
    pitch = 38
    name_size, meta_size = 13.0, 11.0

    full = [r for r in reports if r.get("thread_mode") != "latest"]
    latest = [r for r in reports if r.get("thread_mode") == "latest"]
    groups: list[tuple[str | None, list[dict[str, Any]]]] = []
    if full:
        groups.append((None, full))
    if latest:
        groups.append(
            ("Latest message only: quoted history is dropped on purpose, so Thread is not scored (5-axis mean)", latest)
        )

    label_w = 150.0
    for r in reports:
        label_w = max(
            label_w,
            _text_w(str(r["display_name"]), name_size, bold=True),
            _text_w(str(r["engine_version"]), meta_size),
        )
    label_w = min(label_w, 270.0)
    cells_x = pad + label_w + 18
    cells_w = len(AXES) * cell_w + (len(AXES) - 1) * gap
    value_w = 48.0
    hp_x = cells_x + cells_w + 34
    hp_w = width - pad - value_w - hp_x

    head_y = 124.0
    body_h = sum(len(rows) * pitch + (30 if title else 0) for title, rows in groups) + (14 * max(0, len(groups) - 1))
    height = int(head_y + 12 + body_h + 34) if reports else 220

    parts = _svg_open(width, height, t, "Email-to-Markdown benchmark: score by axis for each engine")
    parts.append(_text(pad, 34, "Score by axis", size=17, fill=t["ink"], weight=600))
    eml_label = _eml_count_label(reports)
    has_ci = any(_ci_of(r) for r in reports)
    subtitle = f"{eml_label} planted-truth .eml fixtures. 0 is worst, 1 is ideal. Composite is the unweighted mean of the axes"
    subtitle += "; the line through each dot is its 95% bootstrap interval." if has_ci else "."
    parts.append(_text(pad, 55, subtitle, size=12, fill=t["ink2"]))

    if not reports:
        parts.append(_text(width / 2, 130, "No engine result JSONs found.", size=13, fill=t["ink2"], anchor="middle"))
        parts.append("</svg>\n")
        return "\n".join(parts)

    _legend(parts, pad, 82, t, reports)
    # Ramp key, right-aligned.
    key_steps = 7
    key_w = key_steps * 14
    key_x = width - pad - key_w - 12
    parts.append(_text(key_x - 8, 82, "score 0", size=11, fill=t["ink2"], anchor="end"))
    for i in range(key_steps):
        parts.append(
            f'<rect x="{key_x + i * 14:.1f}" y="72" width="12" height="12" rx="2" '
            f'fill="{_ramp_color(i / (key_steps - 1), t)}"/>'
        )
    parts.append(_text(key_x + key_w + 2, 82, "1", size=11, fill=t["ink2"]))

    # Column headers.
    for a_idx, (key, _label, _color) in enumerate(AXES):
        cx = cells_x + a_idx * (cell_w + gap) + cell_w / 2
        parts.append(_text(cx, head_y - 8, _CHART_AXIS_LABELS[key], size=11.5, fill=t["ink2"], anchor="middle"))
    parts.append(_text(hp_x + hp_w / 2, head_y - 8, "Composite", size=11.5, fill=t["ink2"], anchor="middle"))

    y = head_y + 6
    for g_idx, (title, rows) in enumerate(groups):
        if g_idx > 0:
            y += 14
        if title:
            parts.append(_text(pad, y + 14, title, size=12, fill=t["ink2"]))
            y += 30
        group_top = y
        group_bottom = y + len(rows) * pitch - (pitch - cell_h)
        for tick in (0.0, 0.5, 1.0):
            gx = hp_x + tick * hp_w
            parts.append(
                f'<line x1="{gx:.1f}" y1="{group_top - 3:.1f}" x2="{gx:.1f}" y2="{group_bottom + 3:.1f}" '
                f'stroke="{t["grid"]}" stroke-width="1"/>'
            )
            if g_idx == len(groups) - 1:
                parts.append(
                    _text(gx, group_bottom + 20, f"{tick:g}", size=11, fill=t["ink2"], anchor="middle", tabular=True)
                )
        for report in rows:
            agg = report["aggregates"]
            name = str(report["display_name"])
            parts.append(_text(pad, y + 13, name, size=name_size, fill=t["ink"], weight=600))
            parts.append(_text(pad, y + 27, str(report["engine_version"]), size=meta_size, fill=t["ink2"]))
            for a_idx, (key, label, _color) in enumerate(AXES):
                x = cells_x + a_idx * (cell_w + gap)
                raw = agg.get(key)
                if raw is None:
                    reason = (
                        "n/a (latest mode: quoted prior turns are stripped on purpose)"
                        if key == "thread_fidelity" and report.get("thread_mode") == "latest"
                        else "n/a (no applicable fixtures)"
                    )
                    parts.append(
                        f'<g><title>{escape(name)}, {escape(label)}: {escape(reason)}</title>'
                        f'<rect x="{x:.1f}" y="{y:.1f}" width="{cell_w}" height="{cell_h}" rx="4" fill="{t["na"]}"/>'
                        + _text(x + cell_w / 2, y + 19.5, "n/a", size=12, fill=t["ink2"], anchor="middle")
                        + "</g>"
                    )
                    continue
                value = float(raw)
                fill = _ramp_color(value, t)
                parts.append(
                    f'<g><title>{escape(name)}, {escape(label)}: {value:.3f}</title>'
                    f'<rect x="{x:.1f}" y="{y:.1f}" width="{cell_w}" height="{cell_h}" rx="4" fill="{fill}"/>'
                    + _text(
                        x + cell_w / 2, y + 19.5, _fmt_unit(value), size=12, fill=_ink_on(fill), anchor="middle",
                        weight=500, tabular=True,
                    )
                    + "</g>"
                )
            score = headline_of(report)
            if score is not None:
                cy = y + cell_h / 2
                color = t["publisher"] if _is_publisher(report) else t["other"]
                ci = _ci_of(report)
                tip = f"{name}, composite: {score:.3f}"
                marks = ""
                if ci is not None:
                    tip += f" (95% interval {ci[0]:.3f} to {ci[1]:.3f})"
                    marks += (
                        f'<line x1="{hp_x + max(0.0, ci[0]) * hp_w:.1f}" y1="{cy:.1f}" '
                        f'x2="{hp_x + min(1.0, ci[1]) * hp_w:.1f}" y2="{cy:.1f}" stroke="{color}" '
                        f'stroke-width="2" stroke-linecap="round"/>'
                    )
                marks += (
                    f'<circle cx="{hp_x + max(0.0, min(1.0, score)) * hp_w:.1f}" cy="{cy:.1f}" r="5" '
                    f'fill="{color}" stroke="{t["surface"]}" stroke-width="2"/>'
                )
                parts.append(f"<g><title>{escape(tip)}</title>{marks}</g>")
                parts.append(
                    _text(width - pad, cy + 4.5, _fmt_unit(score), size=13, fill=t["ink"], anchor="end", weight=600,
                          tabular=True)
                )
            y += pitch

    parts.append("</svg>\n")
    return "\n".join(parts)


_Box = tuple[float, float, float, float]  # x0, y0, x1, y1


def _boxes_overlap(a: _Box, b: _Box) -> bool:
    return not (a[2] <= b[0] or a[0] >= b[2] or a[3] <= b[1] or a[1] >= b[3])


def generate_fidelity_vs_tokens_svg(reports: list[dict[str, Any]], *, theme: str = "light") -> str:
    """Composite score (with its 95% interval) against median output tokens."""
    t = THEMES[theme]
    width, height = 960, 540
    left, right, top, bottom = 86, 44, 112, 62
    plot_w = width - left - right
    plot_h = height - top - bottom
    inset = 14.0

    def y_pos(val: float) -> float:
        return top + inset + (1.0 - max(0.0, min(1.0, val))) * (plot_h - 2 * inset)

    parts = _svg_open(width, height, t, "Composite score against median output tokens per message")
    parts.append(_text(24, 34, "Composite score against output size", size=17, fill=t["ink"], weight=600))
    has_latest = any(r.get("thread_mode") == "latest" for r in reports)
    has_ci = any(_ci_of(r) for r in reports if r.get("thread_mode") != "latest")
    subtitle = "Full-thread engines. Higher and further left is better: the same score from fewer tokens."
    if has_ci:
        subtitle += " Vertical lines are 95% bootstrap intervals."
    parts.append(_text(24, 55, subtitle, size=12, fill=t["ink2"]))
    if has_latest:
        parts.append(
            _text(24, 72, "Latest-message-only rows are left out: their 5-axis score is on a different scale.",
                  size=12, fill=t["ink2"])
        )

    points: list[tuple[dict[str, Any], float, float]] = []
    for r in reports:
        agg = r["aggregates"]
        tok = agg.get("median_tokens_o200k")
        comp = agg.get("composite_score")
        if r.get("thread_mode") != "latest" and tok is not None and tok > 0 and comp is not None:
            points.append((r, float(tok), float(comp)))

    _legend(parts, 24, 96, t, [p[0] for p in points] or reports)

    for y_tick in (0.0, 0.2, 0.4, 0.6, 0.8, 1.0):
        py = y_pos(y_tick)
        parts.append(
            f'<line x1="{left}" y1="{py:.1f}" x2="{left + plot_w}" y2="{py:.1f}" stroke="{t["grid"]}" stroke-width="1"/>'
        )
        parts.append(_text(left - 10, py + 4, f"{y_tick:.1f}", size=11, fill=t["ink2"], anchor="end", tabular=True))
    parts.append(
        f'<text x="24" y="{top + plot_h / 2:.1f}" text-anchor="middle" transform="rotate(-90 24 {top + plot_h / 2:.1f})" '
        f'font-family="{_SANS}" font-size="12" fill="{t["ink2"]}">Composite score (0 to 1)</text>'
    )
    parts.append(
        _text(left + plot_w / 2, height - 14, "Median tokens per converted message (o200k_base, log scale)",
              size=12, fill=t["ink2"], anchor="middle")
    )

    if not points:
        parts.append(
            _text(left + plot_w / 2, top + plot_h / 2, "Token counts unavailable (install tiktoken, then run the benchmark).",
                  size=13, fill=t["ink2"], anchor="middle")
        )
        parts.append("</svg>\n")
        return "\n".join(parts)

    min_tok = min(p[1] for p in points)
    max_tok = max(p[1] for p in points)
    log_min = math.floor(math.log10(max(0.5, min_tok * 0.65)) * 4.0) / 4.0
    log_max = math.ceil(math.log10(max(min_tok * 1.5, max_tok * 1.4)) * 4.0) / 4.0
    if log_max - log_min < 0.6:
        log_max = log_min + 0.6

    def x_pos(tok: float) -> float:
        return left + ((math.log10(tok) - log_min) / (log_max - log_min)) * plot_w

    for tick in (1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000):
        if log_min <= math.log10(tick) <= log_max:
            px = x_pos(tick)
            parts.append(
                f'<line x1="{px:.1f}" y1="{top}" x2="{px:.1f}" y2="{top + plot_h}" stroke="{t["grid"]}" stroke-width="1"/>'
            )
            parts.append(_text(px, top + plot_h + 18, f"{tick:,}", size=11, fill=t["ink2"], anchor="middle", tabular=True))
    parts.append(
        f'<line x1="{left}" y1="{top + plot_h}" x2="{left + plot_w}" y2="{top + plot_h}" stroke="{t["axis"]}" stroke-width="1"/>'
    )

    plotted: list[tuple[dict[str, Any], float, float, float, float, tuple[float, float] | None]] = []
    for report, tok, comp in points:
        plotted.append((report, tok, comp, x_pos(tok), y_pos(comp), _ci_of(report)))

    label_size = 12.0
    obstacles: list[_Box] = []
    for _r, _tok, _comp, px, py, ci in plotted:
        obstacles.append((px - 8, py - 8, px + 8, py + 8))
        if ci is not None:
            obstacles.append((px - 3, y_pos(ci[1]) - 2, px + 3, y_pos(ci[0]) + 2))

    whiskers: list[str] = []
    dots: list[str] = []
    leaders: list[str] = []
    labels: list[str] = []
    placed: list[_Box] = []
    order = sorted(range(len(plotted)), key=lambda i: (plotted[i][4], plotted[i][3]))
    offsets = [(12.0, 0.0), (-12.0, 0.0)]
    for dy in (16.0, -16.0, 30.0, -30.0, 46.0, -46.0, 62.0, -62.0, 80.0, -80.0):
        offsets.extend([(14.0, dy), (-14.0, dy)])

    for i in order:
        report, tok, comp, px, py, ci = plotted[i]
        color = t["publisher"] if _is_publisher(report) else t["other"]
        name = str(report["display_name"])
        tip = f"{name}: composite {comp:.3f}, median {int(round(tok))} tokens"
        if ci is not None:
            tip += f" (95% interval {ci[0]:.3f} to {ci[1]:.3f})"
            whiskers.append(
                f'<line x1="{px:.1f}" y1="{y_pos(ci[1]):.1f}" x2="{px:.1f}" y2="{y_pos(ci[0]):.1f}" '
                f'stroke="{color}" stroke-width="2" stroke-linecap="round"/>'
            )
        dots.append(
            f'<circle data-engine="{escape(str(report.get("engine", "")))}" cx="{px:.1f}" cy="{py:.1f}" r="5" '
            f'fill="{color}" stroke="{t["surface"]}" stroke-width="2">'
            f"<title>{escape(tip)}</title></circle>"
        )
        text_w = _text_w(name, label_size, bold=_is_publisher(report))
        own: list[_Box] = [(px - 8, py - 8, px + 8, py + 8)]
        if ci is not None:
            own.append((px - 3, y_pos(ci[1]) - 2, px + 3, y_pos(ci[0]) + 2))
        chosen: tuple[float, float, str, _Box] | None = None
        fallback: tuple[float, float, str, _Box] | None = None
        for dx, dy in offsets:
            anchor = "start" if dx > 0 else "end"
            lx, ly = px + dx, py + dy + 4
            x0 = lx if anchor == "start" else lx - text_w
            box: _Box = (x0 - 3, ly - label_size, x0 + text_w + 3, ly + 4)
            if box[0] < left + 2 or box[2] > left + plot_w - 2 or box[1] < top + 2 or box[3] > top + plot_h - 2:
                continue
            if fallback is None:
                fallback = (lx, ly, anchor, box)
            if any(_boxes_overlap(box, b) for b in placed):
                continue
            if any(_boxes_overlap(box, b) for b in obstacles if b not in own):
                continue
            if dy != 0 and any(_boxes_overlap(box, b) for b in own):
                continue
            chosen = (lx, ly, anchor, box)
            break
        if chosen is None:
            chosen = fallback or (px + 12, py + 4, "start", (px + 9, py - 8, px + 15 + text_w, py + 8))
        lx, ly, anchor, box = chosen
        placed.append(box)
        if abs(ly - 4 - py) > 8:
            leaders.append(
                f'<line x1="{px:.1f}" y1="{py:.1f}" x2="{lx + (-3 if anchor == "start" else 3):.1f}" y2="{ly - 4:.1f}" '
                f'stroke="{t["axis"]}" stroke-width="1"/>'
            )
        labels.append(
            _text(lx, ly, name, size=label_size, fill=t["ink"], anchor=anchor, weight=600 if _is_publisher(report) else 400)
        )

    parts.extend(leaders)
    parts.extend(whiskers)
    parts.extend(dots)
    parts.extend(labels)
    parts.append("</svg>\n")
    return "\n".join(parts)


README_START_MARKER = "<!-- SCORECARD:START -->"
README_END_MARKER = "<!-- SCORECARD:END -->"


def expected_chart_files(reports: list[dict[str, Any]]) -> dict[str, str]:
    """Return the expected SVG file name -> content for light and dark themes, in memory."""
    files: dict[str, str] = {}
    # README embeds pick the "-dark" file for dark themes through a <picture> element.
    for theme, suffix in (("light", ""), ("dark", "-dark")):
        files[f"scorecard{suffix}.svg"] = generate_scorecard_svg(reports, theme=theme)
        files[f"fidelity_vs_tokens{suffix}.svg"] = generate_fidelity_vs_tokens_svg(reports, theme=theme)
    return files


def update_readme_text(content: str, markdown_tables: str) -> str | None:
    """Return README content with the SCORECARD block replaced.

    None when either marker is missing or the first END marker comes before the
    first START marker.
    """
    start_idx = content.find(README_START_MARKER)
    end_idx = content.find(README_END_MARKER)
    if start_idx < 0 or end_idx < 0 or end_idx < start_idx:
        return None
    before = content[:start_idx]
    after = content[end_idx + len(README_END_MARKER) :]
    return f"{before}{README_START_MARKER}\n{markdown_tables}{README_END_MARKER}{after}"


def render_charts_and_tables(
    results_dir: Path,
    charts_dir: Path,
    *,
    readme_path: Path | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Write the SVG charts (light and dark); return the loaded reports and the Markdown block."""
    reports = load_results(results_dir)
    charts_dir.mkdir(parents=True, exist_ok=True)
    for name, content in expected_chart_files(reports).items():
        (charts_dir / name).write_text(content, encoding="utf-8", newline="\n")
    markdown_tables = render_markdown_tables(reports)

    if readme_path is not None and readme_path.exists():
        content = readme_path.read_text(encoding="utf-8")
        updated = update_readme_text(content, markdown_tables)
        if updated is not None:
            readme_path.write_text(updated, encoding="utf-8", newline="\n")

    return reports, markdown_tables
