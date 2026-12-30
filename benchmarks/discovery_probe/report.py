"""Aggregation, Wilson intervals, Markdown rendering, and before/after comparison.

Rate definitions (denominator is successful runs in the arm unless noted):

- organic_mention_rate: answer named dead-letter on unbranded discovery prompts
  (expects_discovery=True), excluding branded_controls so controls do not create
  an artificial mention floor.
- mention_rate: answer named dead-letter across all prompts in the slice.
- search_ran_rate: the provider reported that a web search executed.
- citation_rate: answer cited an owned dead-letter source (GitHub repo, PyPI
  project, bigcactuslabs.xyz).
- third_party_citation_rate: answer cited any URL outside owned sources.
- mbox_accuracy / license_accuracy / install_validity: among runs that stated
  the fact about dead-letter, the share that stated it correctly.

Markdown output contains only aggregates and fixed labels, never model text,
so untrusted output cannot inject content into a rendered report.
"""

from __future__ import annotations

import math
from collections import Counter
from typing import Any, Iterable, Mapping

from . import SCHEMA

Z95 = 1.959963984540054
LICENSE_TARGET = "Apache-2.0"
RATE_METRICS = (
    "organic_mention_rate",
    "mention_rate",
    "search_ran_rate",
    "citation_rate",
    "third_party_citation_rate",
    "mbox_accuracy",
    "license_accuracy",
    "install_validity",
)


def wilson_ci(k: int, n: int, z: float = Z95) -> tuple[float | None, float | None, float | None]:
    """Wilson score interval as ``(rate, low, high)``; all ``None`` without observations."""
    if n < 0 or k < 0 or k > n:
        raise ValueError(f"invalid counts k={k}, n={n}")
    if n == 0:
        return (None, None, None)
    p = k / n
    denominator = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denominator
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denominator
    # The bounds at k=0 and k=n are exactly 0 and 1; avoid float residue.
    lo = 0.0 if k == 0 else max(0.0, center - half)
    hi = 1.0 if k == n else min(1.0, center + half)
    return (p, lo, hi)


def _rate(k: int, n: int) -> dict[str, Any]:
    rate, lo, hi = wilson_ci(k, n)
    return {"k": k, "n": n, "rate": rate, "ci95": None if rate is None else [lo, hi]}


def arm_key(engine: str, search_enabled: bool) -> str:
    return f"{engine}|{'search' if search_enabled else 'no_search'}"


def _stats(results: list[Mapping[str, Any]]) -> dict[str, Any]:
    ok = [r for r in results if r.get("ok") and r.get("score")]
    scores = [r["score"] for r in ok]
    organic = [r["score"] for r in ok if r.get("expects_discovery", True)]
    n = len(ok)
    mbox = [s["mbox_fact_status"] for s in scores if s["mbox_fact_status"] != "not_stated"]
    lic = [s["license_fact_status"] for s in scores if s["license_fact_status"] != "not_stated"]
    inst = [s["install_cmd_status"] for s in scores if s["install_cmd_status"] != "not_stated"]
    competitors = Counter(c for s in scores for c in s["competitors_mentioned"])
    return {
        "n": n,
        "errors": len(results) - n,
        "organic_mention_rate": _rate(sum(s["mentioned_dead_letter"] for s in organic), len(organic)),
        "mention_rate": _rate(sum(s["mentioned_dead_letter"] for s in scores), n),
        "search_ran_rate": _rate(sum(bool(r.get("search_ran")) for r in ok), n),
        "citation_rate": _rate(sum(s["cited_owned"] for s in scores), n),
        "third_party_citation_rate": _rate(sum(s["cited_third_party"] for s in scores), n),
        "mbox_accuracy": _rate(mbox.count("accurate"), len(mbox)),
        "mbox_stale_eml_only": mbox.count("stale_eml_only"),
        "license_accuracy": _rate(lic.count("accurate_apache"), len(lic)),
        "license_stale_polyform": lic.count("stale_polyform"),
        "license_stale_mit": lic.count("stale_mit"),
        "license_conflict_reported": lic.count("conflict_reported"),
        "install_validity": _rate(inst.count("valid"), len(inst)),
        "top_competitors": [[name, count] for name, count in
                            sorted(competitors.items(), key=lambda item: (-item[1], item[0]))[:10]],
    }


def summarize(results: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Pooled stats per (engine, search_enabled) arm, with per-group breakdowns."""
    arms: dict[str, list[Mapping[str, Any]]] = {}
    for result in results:
        arms.setdefault(arm_key(result["engine"], bool(result["search_enabled"])), []).append(result)
    summary: dict[str, Any] = {}
    for key in sorted(arms):
        rows = arms[key]
        groups: dict[str, list[Mapping[str, Any]]] = {}
        for row in rows:
            groups.setdefault(row["group"], []).append(row)
        summary[key] = {**_stats(rows), "groups": {g: _stats(groups[g]) for g in sorted(groups)}}
    return summary


def build_report(*, timestamp_utc: str, system_prompt: str, system_prompt_sha256: str,
                 engines: list[dict[str, Any]], runs_per_prompt: int,
                 results: list[dict[str, Any]],
                 prompts_sha256: str | None = None,
                 prompt_ids: list[str] | None = None) -> dict[str, Any]:
    report: dict[str, Any] = {
        "schema": SCHEMA,
        "license_target": LICENSE_TARGET,
        "timestamp_utc": timestamp_utc,
        "system_prompt": system_prompt,
        "system_prompt_sha256": system_prompt_sha256,
        "engines": engines,
        "runs_per_prompt": runs_per_prompt,
        "results": results,
        "summary": summarize(results),
    }
    if prompts_sha256 is not None:
        report["prompts_sha256"] = prompts_sha256
    if prompt_ids is not None:
        report["prompt_ids"] = list(prompt_ids)
    return report


def validate_report(report: Any) -> dict[str, Any]:
    if not isinstance(report, dict) or report.get("schema") != SCHEMA:
        raise ValueError(f"not a {SCHEMA} report")
    for key in ("timestamp_utc", "system_prompt_sha256", "engines", "runs_per_prompt", "results", "summary"):
        if key not in report:
            raise ValueError(f"report is missing {key!r}")
    return report


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def _cell(rate: Mapping[str, Any]) -> str:
    if rate["rate"] is None:
        return "n/a (0)"
    lo, hi = rate["ci95"]
    return f"{_pct(rate['rate'])} [{_pct(lo)}–{_pct(hi)}] ({rate['k']}/{rate['n']})"


def _md_arm(arm: str) -> str:
    """Format an arm key safely for Markdown table cells without breaking columns."""
    return arm.replace("|", " / ")


def _md_escape(text: str) -> str:
    return text.replace("|", "\\|")


def render_markdown(report: Mapping[str, Any]) -> str:
    report = validate_report(dict(report))
    lines = [
        "# dead-letter discovery probe",
        "",
        f"- Run: {report['timestamp_utc']}",
        f"- System prompt SHA-256: `{report['system_prompt_sha256']}`",
        *(
            [f"- Prompts SHA-256: `{report['prompts_sha256']}`"]
            if report.get("prompts_sha256")
            else []
        ),
        f"- Runs per prompt: {report['runs_per_prompt']}",
        "- Engines: " + ", ".join(
            f"{e.get('engine')} `{e.get('model')}` (effort {e.get('effort') or 'n/a'}, "
            f"search {'on' if e.get('search_enabled') else 'off'})" for e in report["engines"]),
        "",
        "Rates show Wilson 95% intervals and k/n.",
        "",
        "| Arm | n | Errors | Organic mention | All mention | Search ran | Owned citation | Third-party citation |"
        " MBOX accurate | License accurate | Install valid |",
        "| --- | ---: | ---: | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for key, arm in report["summary"].items():
        arm_label = _md_arm(key)
        lines.append(
            f"| {arm_label} | {arm['n']} | {arm['errors']} | {_cell(arm['organic_mention_rate'])} | "
            f"{_cell(arm['mention_rate'])} | "
            f"{_cell(arm['search_ran_rate'])} | {_cell(arm['citation_rate'])} | "
            f"{_cell(arm['third_party_citation_rate'])} | {_cell(arm['mbox_accuracy'])} | "
            f"{_cell(arm['license_accuracy'])} | {_cell(arm['install_validity'])} |")
    lines += ["", "## Mention rate by group", "", "| Arm | Group | n | Mention |", "| --- | --- | ---: | --- |"]
    for key, arm in report["summary"].items():
        arm_label = _md_arm(key)
        for group, stats in arm["groups"].items():
            lines.append(f"| {arm_label} | {_md_escape(group)} | {stats['n']} | {_cell(stats['mention_rate'])} |")
    lines += ["", "## Stale facts and competitors", "",
              "| Arm | Stale `.eml`-only | Stale PolyForm | Stale MIT | License conflict | Top competitors |",
              "| --- | ---: | ---: | ---: | ---: | --- |"]
    for key, arm in report["summary"].items():
        arm_label = _md_arm(key)
        top = ", ".join(f"{name} ({count})" for name, count in arm["top_competitors"][:5]) or "none"
        lines.append(f"| {arm_label} | {arm['mbox_stale_eml_only']} | {arm.get('license_stale_polyform', 'n/a')} | "
                     f"{arm['license_stale_mit']} | {arm['license_conflict_reported']} | {_md_escape(top)} |")
    return "\n".join(lines) + "\n"


def _overlap(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool | None:
    if a.get("ci95") is None or b.get("ci95") is None:
        return None
    return a["ci95"][0] <= b["ci95"][1] and b["ci95"][0] <= a["ci95"][1]


def _prompt_signature(report: Mapping[str, Any]) -> tuple[str | None, tuple[str, ...], tuple[str, ...]]:
    sha = report.get("prompts_sha256")
    raw_ids = report.get("prompt_ids")
    if isinstance(raw_ids, list):
        pids = tuple(sorted(str(x) for x in raw_ids))
    else:
        pids = tuple(sorted({str(r["prompt_id"]) for r in report.get("results", []) if "prompt_id" in r}))
    groups = tuple(sorted({str(r["group"]) for r in report.get("results", []) if "group" in r}))
    return (sha if isinstance(sha, str) else None, pids, groups)


def compare_reports(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, Any]:
    """Structured before/after diffs plus a Markdown table."""
    before = validate_report(dict(before))
    after = validate_report(dict(after))
    warnings = []
    if before["system_prompt_sha256"] != after["system_prompt_sha256"]:
        warnings.append("System prompts differ; rates are not directly comparable.")
    if _prompt_signature(before) != _prompt_signature(after):
        warnings.append("Selected prompt sets or prompt wording differ; pooled deltas are not directly comparable.")
    pins = lambda r: sorted((e.get("engine"), e.get("model"), e.get("effort")) for e in r["engines"])  # noqa: E731
    if pins(before) != pins(after):
        warnings.append("Engine model or effort pins differ between runs.")
    b_target = before.get("license_target")
    a_target = after.get("license_target")
    if b_target != a_target or not b_target or not a_target:
        warnings.append(
            f"License targets differ or are unrecorded ({b_target or 'missing'} vs {a_target or 'missing'}); "
            "license accuracy rates are not directly comparable."
        )
    rows = []
    for arm in sorted(set(before["summary"]) | set(after["summary"])):
        b_arm, a_arm = before["summary"].get(arm), after["summary"].get(arm)
        for metric in RATE_METRICS:
            b = b_arm[metric] if b_arm else None
            a = a_arm[metric] if a_arm else None
            b_rate = b["rate"] if b else None
            a_rate = a["rate"] if a else None
            delta = None if b_rate is None or a_rate is None else (a_rate - b_rate) * 100
            rows.append({
                "arm": arm, "metric": metric, "before": b, "after": a,
                "delta_pp": delta, "ci_overlap": _overlap(b, a) if a and b else None,
            })
    lines = [
        "# dead-letter discovery probe: before -> after",
        "",
        f"- Before: {before['timestamp_utc']}",
        f"- After: {after['timestamp_utc']}",
        *(f"- **Warning:** {w}" for w in warnings),
        "",
        "Non-overlapping Wilson 95% intervals suggest a real change; overlapping ones do not rule it out.",
        "",
        "| Arm | Metric | Before -> After | Δ pp | 95% CIs overlap |",
        "| --- | --- | --- | ---: | --- |",
    ]
    for row in rows:
        b, a = row["before"], row["after"]
        change = f"{_pct(b['rate']) if b else 'absent'} -> {_pct(a['rate']) if a else 'absent'}"
        delta = "n/a" if row["delta_pp"] is None else f"{row['delta_pp']:+.1f}"
        overlap = {True: "yes", False: "**no**", None: "n/a"}[row["ci_overlap"]]
        lines.append(f"| {_md_arm(row['arm'])} | {row['metric']} | {change} | {delta} | {overlap} |")
    return {"warnings": warnings, "rows": rows, "markdown": "\n".join(lines) + "\n"}
