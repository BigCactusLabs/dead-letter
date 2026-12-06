"""Pure-Python SVG chart and Markdown scorecard generator."""

from __future__ import annotations

from html import escape
import json
import math
from pathlib import Path
from typing import Any

AXES: tuple[tuple[str, str, str], ...] = (
    ("mime_clean", "MIME Clean", "#0284c7"),
    ("content_recall", "Content Recall", "#0d9488"),
    ("structure_fidelity", "Structure", "#4f46e5"),
    ("thread_fidelity", "Thread Fidelity", "#7c3aed"),
    ("noise_suppression", "Noise Suppr.", "#d97706"),
    ("safety_score", "Safety (Harmonic)", "#059669"),
)

ENGINE_COLORS: tuple[str, ...] = (
    "#0d9488",
    "#4f46e5",
    "#e11d48",
    "#d97706",
    "#0284c7",
    "#7c3aed",
    "#db2777",
    "#65a30d",
    "#ea580c",
    "#475569",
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


def render_markdown_tables(reports: list[dict[str, Any]]) -> str:
    """Render primary and secondary Markdown comparison tables from engine reports."""
    if not reports:
        return "_No benchmark results found._\n"

    eml_label = _eml_count_label(reports)
    full_reports = [r for r in reports if r.get("thread_mode") != "latest"]
    latest_reports = [r for r in reports if r.get("thread_mode") == "latest"]

    lines: list[str] = []
    if full_reports:
        lines.extend([
            f"### Core 6-Axis Scorecard (Full-Thread Mode, {eml_label} `.eml` fixtures)",
            "",
            "| Engine | Thread Mode | License | MIME Clean | Content | Structure | Thread | Noise Suppr. | Safety | Composite |",
            "| --- | :---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ])
        for r in full_reports:
            agg = r["aggregates"]
            name = f"{r['display_name']} (`{r['engine_version']}`)"
            lines.append(
                f"| {name} | `{r['thread_mode']}` | {r['license']} "
                f"| {_fmt_score(agg.get('mime_clean'))} "
                f"| {_fmt_score(agg.get('content_recall'))} "
                f"| {_fmt_score(agg.get('structure_fidelity'))} "
                f"| {_fmt_score(agg.get('thread_fidelity'))} "
                f"| {_fmt_score(agg.get('noise_suppression'))} "
                f"| {_fmt_score(agg.get('safety_score'))} "
                f"| **{_fmt_score(agg.get('composite_score'), digits=3)}** |"
            )

    if latest_reports:
        if lines:
            lines.append("")
        lines.extend([
            "### Latest-Message-Only Mode (Prior Quoted Turns Intentionally Stripped)",
            "",
            "| Engine | Thread Mode | License | MIME Clean | Content | Structure | Thread | Noise Suppr. | Safety | 5-Axis Score |",
            "| --- | :---: | --- | ---: | ---: | ---: | :---: | ---: | ---: | ---: |",
        ])
        for r in latest_reports:
            agg = r["aggregates"]
            name = f"{r['display_name']} (`{r['engine_version']}`)"
            score_5 = agg.get("latest_5axis_score")
            lines.append(
                f"| {name} | `{r['thread_mode']}` | {r['license']} "
                f"| {_fmt_score(agg.get('mime_clean'))} "
                f"| {_fmt_score(agg.get('content_recall'))} "
                f"| {_fmt_score(agg.get('structure_fidelity'))} "
                "| n/a (latest) "
                f"| {_fmt_score(agg.get('noise_suppression'))} "
                f"| {_fmt_score(agg.get('safety_score'))} "
                f"| **{_fmt_score(score_5, digits=3)}** |"
            )
        lines.extend([
            "",
            "_Latest-message mode intentionally omits quoted prior turns to reduce token cost; "
            "`Thread` is `n/a` rather than `0.00`, and its 5-axis score is kept separate from "
            "the 6-axis full-thread ranking above._",
        ])

    lines.extend([
        "",
        "### Safety Breakdown, MBOX, Tables & Token Efficiency",
        "",
        "| Engine | Hidden Blocked | Benign Kept | Table Fidelity | MBOX Native | MBOX Splitter | Median Tokens (`o200k`) | Tok/Fact | Median ms | Failed |",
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

    return "\n".join(lines) + "\n"


def generate_scorecard_svg(reports: list[dict[str, Any]]) -> str:
    """Build a crisp horizontal grouped-bar SVG across the 6 primary axes."""
    width = 960
    left_pad = 240
    right_pad = 64
    plot_width = width - left_pad - right_pad
    top_pad = 96
    bar_h = 13
    bar_gap = 4
    axes_count = len(AXES)
    group_h = axes_count * (bar_h + bar_gap) + 22
    height = max(260, top_pad + max(1, len(reports)) * group_h + 36)

    eml_label = _eml_count_label(reports)
    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-label="Email-to-Markdown 6-axis scorecard">',
        '<rect x="0" y="0" width="100%" height="100%" rx="12" fill="#ffffff" stroke="#cbd5e1" stroke-width="1"/>',
        '<text x="24" y="34" font-family="ui-sans-serif, -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif" '
        'font-size="18" font-weight="700" fill="#0f172a">Email-to-Markdown &amp; Safety Benchmark Scorecard</text>',
        '<text x="24" y="54" font-family="ui-sans-serif, -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif" '
        f'font-size="12" fill="#475569">{escape(eml_label)} planted-truth .eml fixtures across 6 axes (0.00 = worst, 1.00 = ideal)</text>',
    ]

    # Top legend
    lx = 24
    for _key, label, color in AXES:
        parts.append(f'<rect x="{lx}" y="68" width="10" height="10" rx="2" fill="{color}"/>')
        parts.append(
            f'<text x="{lx + 14}" y="77" font-family="ui-sans-serif, -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif" '
            f'font-size="11" fill="#334155">{escape(label)}</text>'
        )
        lx += 14 + len(label) * 6.5 + 16

    # Vertical gridlines 0.00 .. 1.00
    grid_top = top_pad - 6
    grid_bottom = height - 26
    for tick in (0.0, 0.25, 0.50, 0.75, 1.00):
        gx = left_pad + tick * plot_width
        parts.append(
            f'<line x1="{gx:.1f}" y1="{grid_top}" x2="{gx:.1f}" y2="{grid_bottom}" '
            f'stroke="#e2e8f0" stroke-width="1" stroke-dasharray="3,3"/>'
        )
        parts.append(
            f'<text x="{gx:.1f}" y="{height - 10}" text-anchor="middle" '
            f'font-family="ui-monospace, SFMono-Regular, Menlo, monospace" font-size="10" fill="#64748b">'
            f'{tick:.2f}</text>'
        )

    if not reports:
        parts.append(
            f'<text x="{width / 2:.1f}" y="{height / 2:.1f}" text-anchor="middle" '
            f'font-family="ui-sans-serif, sans-serif" font-size="14" fill="#64748b">'
            'No engine result JSONs found.</text>'
        )
        parts.append("</svg>\n")
        return "\n".join(parts)

    for r_idx, report in enumerate(reports):
        agg = report["aggregates"]
        gy = top_pad + r_idx * group_h
        if r_idx > 0:
            parts.append(
                f'<line x1="24" y1="{gy - 10}" x2="{width - 24}" y2="{gy - 10}" stroke="#f1f5f9" stroke-width="1"/>'
            )

        title = escape(f"{report['display_name']}")
        if report.get("thread_mode") == "latest":
            sub = escape(
                f"{report['engine_version']} | mode: latest | 5-axis: {_fmt_score(agg.get('latest_5axis_score'), digits=3)}"
            )
        else:
            sub = escape(
                f"{report['engine_version']} | mode: {report['thread_mode']} | comp: {_fmt_score(agg.get('composite_score'), digits=3)}"
            )
        mid_y = gy + (axes_count * (bar_h + bar_gap)) / 2
        parts.append(
            f'<text x="24" y="{mid_y - 4:.1f}" font-family="ui-sans-serif, -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif" '
            f'font-size="13" font-weight="600" fill="#0f172a">{title}</text>'
        )
        parts.append(
            f'<text x="24" y="{mid_y + 12:.1f}" font-family="ui-monospace, SFMono-Regular, Menlo, monospace" '
            f'font-size="10.5" fill="#64748b">{sub}</text>'
        )

        for a_idx, (key, _label, color) in enumerate(AXES):
            raw_val = agg.get(key)
            by = gy + a_idx * (bar_h + bar_gap)
            parts.append(
                f'<rect x="{left_pad}" y="{by}" width="{plot_width}" height="{bar_h}" rx="3" fill="#f8fafc"/>'
            )
            if raw_val is None and key == "thread_fidelity" and report.get("thread_mode") == "latest":
                parts.append(
                    f'<rect x="{left_pad}" y="{by}" width="{plot_width}" height="{bar_h}" rx="3" '
                    'fill="#f1f5f9" stroke="#cbd5e1" stroke-width="0.75" stroke-dasharray="3,2"/>'
                )
                parts.append(
                    f'<text x="{left_pad + 8}" y="{by + bar_h - 2.5}" '
                    'font-family="ui-sans-serif, -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif" '
                    'font-size="10" font-style="italic" fill="#64748b">'
                    'n/a (latest mode — quoted prior turns intentionally stripped)</text>'
                )
                continue
            val = float(raw_val or 0.0)
            bw = max(2.0, min(1.0, val) * plot_width) if val > 0 else 2.0
            parts.append(
                f'<rect x="{left_pad}" y="{by}" width="{bw:.1f}" height="{bar_h}" rx="3" fill="{color}" opacity="0.9"/>'
            )
            parts.append(
                f'<text x="{left_pad + bw + 6:.1f}" y="{by + bar_h - 2}" '
                f'font-family="ui-monospace, SFMono-Regular, Menlo, monospace" font-size="10.5" fill="#334155">'
                f'{val:.2f}</text>'
            )

    parts.append("</svg>\n")
    return "\n".join(parts)


def generate_fidelity_vs_tokens_svg(reports: list[dict[str, Any]]) -> str:
    """Build a scatter plot SVG of Composite Fidelity+Safety vs Median Tokens (o200k_base)."""
    width = 960
    height = 540
    left = 86
    right = 44
    top = 78
    bottom = 64
    plot_w = width - left - right
    plot_h = height - top - bottom
    y_pad_top = 18
    y_pad_bot = 12
    y_span = plot_h - y_pad_top - y_pad_bot

    def _y_pos(val: float) -> float:
        return top + y_pad_top + (1.0 - max(0.0, min(1.0, val))) * y_span

    has_latest = any(r.get("thread_mode") == "latest" for r in reports)
    subtitle = (
        "Upper-left is Pareto-optimal across 6 full-thread axes (latest-only mode excluded from 6-axis scale)"
        if has_latest
        else "Upper-left is Pareto-optimal: higher composite fidelity &amp; safety at lower token cost"
    )
    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-label="Composite fidelity vs median token count scatter plot">',
        '<rect x="0" y="0" width="100%" height="100%" rx="12" fill="#ffffff" stroke="#cbd5e1" stroke-width="1"/>',
        '<text x="24" y="34" font-family="ui-sans-serif, -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif" '
        'font-size="18" font-weight="700" fill="#0f172a">Composite Fidelity + Safety vs. Median Tokens (o200k_base)</text>',
        '<text x="24" y="54" font-family="ui-sans-serif, -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif" '
        f'font-size="12" fill="#475569">{subtitle}</text>',
        f'<rect x="{left}" y="{top}" width="{plot_w}" height="{plot_h}" fill="#f8fafc" stroke="#e2e8f0" stroke-width="1"/>',
        f'<text x="{left + 12}" y="{top + 14}" font-family="ui-sans-serif, sans-serif" font-size="10.5" '
        'font-weight="600" fill="#0f766e">Better: high fidelity &amp; safety, fewer tokens</text>',
    ]

    points: list[tuple[dict[str, Any], float, float]] = []
    for r in reports:
        agg = r["aggregates"]
        tok = agg.get("median_tokens_o200k")
        comp = agg.get("composite_score")
        if tok is not None and tok > 0 and comp is not None:
            points.append((r, float(tok), float(comp)))

    # Y-axis gridlines (0.00 to 1.00)
    for y_tick in (0.0, 0.2, 0.4, 0.6, 0.8, 1.0):
        py = _y_pos(y_tick)
        parts.append(
            f'<line x1="{left}" y1="{py:.1f}" x2="{left + plot_w}" y2="{py:.1f}" '
            f'stroke="#e2e8f0" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{left - 10}" y="{py + 4:.1f}" text-anchor="end" '
            f'font-family="ui-monospace, SFMono-Regular, Menlo, monospace" font-size="11" fill="#475569">'
            f'{y_tick:.2f}</text>'
        )

    parts.append(
        f'<text x="24" y="{top + plot_h / 2:.1f}" text-anchor="middle" '
        f'transform="rotate(-90 24 {top + plot_h / 2:.1f})" '
        'font-family="ui-sans-serif, sans-serif" font-size="12" font-weight="600" fill="#334155">'
        'Composite Fidelity + Safety (0-1)</text>'
    )
    parts.append(
        f'<text x="{left + plot_w / 2:.1f}" y="{height - 16}" text-anchor="middle" '
        'font-family="ui-sans-serif, sans-serif" font-size="12" font-weight="600" fill="#334155">'
        'Median Tokens per .eml (o200k_base, log scale)</text>'
    )

    if not points:
        parts.append(
            f'<text x="{left + plot_w / 2:.1f}" y="{top + plot_h / 2:.1f}" text-anchor="middle" '
            'font-family="ui-sans-serif, sans-serif" font-size="13" fill="#64748b">'
            'Token counts unavailable (install tiktoken or run benchmark first).</text>'
        )
        parts.append("</svg>\n")
        return "\n".join(parts)

    min_tok = min(p[1] for p in points)
    max_tok = max(p[1] for p in points)
    log_min = math.floor(math.log10(max(0.5, min_tok * 0.65)) * 4.0) / 4.0
    log_max = math.ceil(math.log10(max(min_tok * 1.5, max_tok * 1.4)) * 4.0) / 4.0
    if log_max - log_min < 0.6:
        log_max = log_min + 0.6

    candidate_ticks = [1, 2, 5, 10, 20, 50, 100, 150, 200, 300, 500, 1000, 2000, 5000, 10000, 25000]
    for tick in candidate_ticks:
        lt = math.log10(tick)
        if log_min <= lt <= log_max:
            px = left + ((lt - log_min) / (log_max - log_min)) * plot_w
            parts.append(
                f'<line x1="{px:.1f}" y1="{top}" x2="{px:.1f}" y2="{top + plot_h}" '
                'stroke="#e2e8f0" stroke-width="1" stroke-dasharray="3,3"/>'
            )
            label = f"{tick // 1000}k" if tick >= 1000 else str(tick)
            parts.append(
                f'<text x="{px:.1f}" y="{top + plot_h + 18}" text-anchor="middle" '
                f'font-family="ui-monospace, SFMono-Regular, Menlo, monospace" font-size="11" fill="#475569">'
                f'{label}</text>'
            )

    # Pre-compute dot coordinates so label placement avoids dots and other labels.
    plotted: list[tuple[int, dict[str, Any], float, float, float, float, str]] = []
    for idx, (report, tok, comp) in enumerate(points):
        color = ENGINE_COLORS[idx % len(ENGINE_COLORS)]
        px = left + ((math.log10(tok) - log_min) / (log_max - log_min)) * plot_w
        py = _y_pos(comp)
        plotted.append((idx, report, tok, comp, px, py, color))

    placed_boxes: list[tuple[float, float, float, float]] = [
        # Reserve the upper-left plot annotation box.
        (left + 6, left + 270, top + 2, top + 22),
    ]
    label_h = 15.0
    pad_x = 6.0
    pad_y = 3.0

    def _box_for(anchor: str, lx: float, ly: float, est_w: float) -> tuple[float, float, float, float]:
        if anchor == "start":
            return (lx - pad_x, lx + est_w + pad_x, ly - label_h + 2 - pad_y, ly + 4 + pad_y)
        return (lx - est_w - pad_x, lx + pad_x, ly - label_h + 2 - pad_y, ly + 4 + pad_y)

    def _overlaps(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
        return not (a[1] <= b[0] or a[0] >= b[1] or a[3] <= b[2] or a[2] >= b[3])

    def _in_plot(box: tuple[float, float, float, float]) -> bool:
        return (
            box[0] >= left + 2
            and box[1] <= left + plot_w - 2
            and box[2] >= top + 4
            and box[3] <= top + plot_h - 4
        )

    def _hits_any_dot(box: tuple[float, float, float, float], self_idx: int) -> bool:
        for other_idx, _r, _t, _c, ox, oy, _col in plotted:
            if other_idx == self_idx:
                continue
            if box[0] - 8 <= ox <= box[1] + 8 and box[2] - 8 <= oy <= box[3] + 8:
                return True
        return False

    leader_lines: list[str] = []
    dot_elements: list[str] = []
    text_elements: list[str] = []

    for idx, report, tok, comp, px, py, color in plotted:
        dot_elements.append(
            f'<circle cx="{px:.1f}" cy="{py:.1f}" r="6.5" fill="{color}" stroke="#ffffff" stroke-width="2"/>'
        )
        raw_label = f"{report['display_name']} ({int(round(tok))} tok, {comp:.3f})"
        est_w = len(raw_label) * 6.4

        # Try natural right/left offsets at increasing vertical deltas until collision-free.
        prefer_right = px < left + plot_w * 0.65
        side_order = ("start", "end") if prefer_right else ("end", "start")
        y_deltas = (0, 18, -18, 36, -36, 54, -54, 72, -72, 90, -90, 108, -108)

        chosen: tuple[str, float, float, tuple[float, float, float, float]] | None = None
        for dy in y_deltas:
            for anchor in side_order:
                lx = px + 11 if anchor == "start" else px - 11
                ly = py + 4 + dy
                box = _box_for(anchor, lx, ly, est_w)
                if not _in_plot(box):
                    continue
                if any(_overlaps(box, pb) for pb in placed_boxes):
                    continue
                if _hits_any_dot(box, idx):
                    continue
                chosen = (anchor, lx, ly, box)
                break
            if chosen is not None:
                break

        if chosen is None:
            # Fallback: allow near-dot placement while still preventing text-on-text overlap.
            for dy in y_deltas:
                for anchor in side_order:
                    lx = px + 11 if anchor == "start" else px - 11
                    ly = py + 4 + dy
                    box = _box_for(anchor, lx, ly, est_w)
                    if _in_plot(box) and not any(_overlaps(box, pb) for pb in placed_boxes):
                        chosen = (anchor, lx, ly, box)
                        break
                if chosen is not None:
                    break

        if chosen is None:
            anchor = side_order[0]
            lx = px + 11 if anchor == "start" else px - 11
            ly = max(top + 22.0, min(top + plot_h - 8.0, py + 4))
            box = _box_for(anchor, lx, ly, est_w)
            chosen = (anchor, lx, ly, box)

        anchor, lx, ly, box = chosen
        placed_boxes.append(box)

        if abs((ly - 4) - py) > 10:
            edge_x = lx - 3 if anchor == "start" else lx + 3
            leader_lines.append(
                f'<line x1="{px:.1f}" y1="{py:.1f}" x2="{edge_x:.1f}" y2="{ly - 4:.1f}" '
                'stroke="#94a3b8" stroke-width="1" stroke-dasharray="2,2"/>'
            )

        label_txt = escape(raw_label)
        text_elements.append(
            f'<text x="{lx:.1f}" y="{ly:.1f}" text-anchor="{anchor}" '
            'font-family="ui-sans-serif, -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif" '
            f'font-size="11.5" font-weight="600" fill="#0f172a">{label_txt}</text>'
        )

    parts.extend(leader_lines)
    parts.extend(dot_elements)
    parts.extend(text_elements)

    parts.append("</svg>\n")
    return "\n".join(parts)


def render_charts_and_tables(
    results_dir: Path,
    charts_dir: Path,
    *,
    readme_path: Path | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Generate both SVG charts, return loaded reports and Markdown summary."""
    reports = load_results(results_dir)
    charts_dir.mkdir(parents=True, exist_ok=True)
    (charts_dir / "scorecard.svg").write_text(generate_scorecard_svg(reports), encoding="utf-8")
    (charts_dir / "fidelity_vs_tokens.svg").write_text(
        generate_fidelity_vs_tokens_svg(reports),
        encoding="utf-8",
    )
    markdown_tables = render_markdown_tables(reports)

    if readme_path is not None and readme_path.exists():
        start_marker = "<!-- SCORECARD:START -->"
        end_marker = "<!-- SCORECARD:END -->"
        content = readme_path.read_text(encoding="utf-8")
        if start_marker in content and end_marker in content:
            before, rest = content.split(start_marker, 1)
            _old, after = rest.split(end_marker, 1)
            updated = f"{before}{start_marker}\n{markdown_tables}{end_marker}{after}"
            readme_path.write_text(updated, encoding="utf-8")

    return reports, markdown_tables
