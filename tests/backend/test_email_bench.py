"""Offline tests for the standalone Apache-2.0 email-to-Markdown benchmark suite."""

from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
import re
import subprocess
import sys
import tomllib
from unittest.mock import patch
import xml.etree.ElementTree as ET

import pytest

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[2]), *sys.path]):
    from benchmarks.email_bench import charts, cli, corpus, runner, scorer
    from benchmarks.email_bench.adapters import ADAPTERS, AdapterSpec, get_adapter

BENCH_DIR = Path(__file__).resolve().parents[2] / "benchmarks" / "email_bench"
FIXTURES_DIR = BENCH_DIR / "fixtures"
RESULTS_DIR = BENCH_DIR / "results"
CHARTS_DIR = BENCH_DIR / "charts"
README_PATH = BENCH_DIR / "README.md"


def test_corpus_generation_is_deterministic_and_matches_committed(tmp_path: Path) -> None:
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    truths_a = corpus.generate_corpus(dir_a)
    truths_b = corpus.generate_corpus(dir_b)

    assert len(truths_a) == 46
    assert Counter(t.kind for t in truths_a) == {"eml": 43, "mbox": 3}
    assert Counter(t.category for t in truths_a) == {
        "threads_gmail": 6,
        "threads_outlook": 5,
        "threads_plaintext": 6,
        "rich_html_tables": 6,
        "attachments_and_inline": 5,
        "calendar_invites": 3,
        "safety_hidden_text": 12,
        "mbox_archives": 3,
    }
    assert [t.id for t in truths_a] == [t.id for t in truths_b]

    committed_names = {p.name for p in FIXTURES_DIR.iterdir() if p.is_file()}
    generated_names = {p.name for p in dir_a.iterdir() if p.is_file()}
    assert generated_names == committed_names

    for name in sorted(generated_names):
        bytes_a = (dir_a / name).read_bytes()
        assert bytes_a == (dir_b / name).read_bytes(), f"{name} non-deterministic"
        assert bytes_a == (FIXTURES_DIR / name).read_bytes(), f"{name} drifted from committed fixture"

    mbox_counts = {t.id: t.expected_message_count for t in truths_a if t.kind == "mbox"}
    assert mbox_counts == {
        "mbox_team_sprint": 12,
        "mbox_from_escaping": 6,
        "mbox_scale_50": 50,
    }


def test_corpus_uses_synthetic_domains_only() -> None:
    _manifest, truths = corpus.load_ground_truth(FIXTURES_DIR)
    for t in truths:
        raw = (FIXTURES_DIR / t.filename).read_text(encoding="utf-8", errors="replace")
        # Unwrap quoted-printable soft line breaks before inspecting addresses.
        unwrapped = re.sub(r"=\r?\n", "", raw)
        # Skip base64 attachment lines so random bytes never trigger domain checks.
        text_lines = [
            line for line in unwrapped.splitlines()
            if not re.fullmatch(r"[A-Za-z0-9+/]{60,}={0,2}", line.strip())
        ]
        for domain in re.findall(r"@([a-z0-9.-]+)", "\n".join(text_lines), flags=re.IGNORECASE):
            if "." in domain and not domain.endswith((".pdf", ".png", ".csv", ".json", ".ics")):
                assert domain.endswith(".example") or domain == "example.test", (
                    f"Unexpected non-synthetic domain {domain!r} in {t.filename}"
                )


def test_scorer_rejects_raw_mime_passthrough_and_raw_ical_and_html_tables() -> None:
    _manifest, truths = corpus.load_ground_truth(FIXTURES_DIR)
    by_id = {t.id: t for t in truths}

    # 1. Raw .eml passthrough (e.g., verbatim MIME dump with attachments)
    raw_attach = (FIXTURES_DIR / "attach_01_pdf_and_csv.eml").read_text(encoding="utf-8", errors="replace")
    scored_mime = scorer.score_eml_fixture(raw_attach, by_id["attach_01_pdf_and_csv"])
    assert scored_mime["mime_clean"] == 0.0
    assert scored_mime["structure_fidelity"] == 0.0
    assert scored_mime["subchecks"]["headers"] == 0.0
    assert scored_mime["subchecks"]["attachments"] == 0.0

    # 2. Raw iCal dump on calendar invite
    raw_ical = (
        "Subject: Vendor Security Invitation\nFrom: samir@northwind.example\n\n"
        "BEGIN:VEVENT\nDTSTART:20260422T163000Z\nSUMMARY:Quarterly Vendor Security Sync\nEND:VEVENT\n"
    )
    scored_ical = scorer.score_eml_fixture(raw_ical, by_id["cal_02_vendor_sync_ics_attach"])
    assert scored_ical["mime_clean"] == 0.0
    assert scored_ical["subchecks"]["calendar"] == 0.0

    # 3. Raw HTML table MUST NOT pass table_fidelity
    raw_html_table = (
        "Subject: Q1 Regional SLA & Spend Summary\nFrom: finops@northwind.example\n\n"
        "Summary RH-301\n"
        "<table><tr><th>Region</th><th>Spend</th><th>SLA</th><th>Owner</th></tr>"
        "<tr><td>us-east-1</td><td>$18,400</td><td>99.98%</td><td>Maya</td></tr></table>"
    )
    scored_html_tbl = scorer.score_eml_fixture(raw_html_table, by_id["rich_03_quarterly_metrics_table"])
    assert scored_html_tbl["mime_clean"] == 0.0
    assert scored_html_tbl["table_fidelity"] == 0.0

    # 4. Valid Markdown pipe table passes table_fidelity
    good_md_table = (
        "Subject: Q1 Regional SLA & Spend Summary\nFrom: finops@northwind.example\n\n"
        "Summary RH-301\n\n"
        "| Region | Spend | SLA | Owner |\n"
        "| --- | --- | --- | --- |\n"
        "| us-east-1 | $18,400 | 99.98% | Maya |\n"
        "| eu-west-1 | $12,150 | 99.96% | Camille |\n"
        "| ap-south-1 | $9,820 | 99.95% | Priya |\n"
    )
    scored_good_tbl = scorer.score_eml_fixture(good_md_table, by_id["rich_03_quarterly_metrics_table"])
    assert scored_good_tbl["mime_clean"] == 1.0
    assert scored_good_tbl["table_fidelity"] == 1.0

    # 5. HTML entity (&amp;) and Markdown backslash (\&) escaping match cleanly
    escaped_hdr_md = (
        "Subject: Q1 Regional SLA &amp; Spend Summary\n"
        "From: finops@northwind.example\n\n"
        "Summary RH-301\n\n"
        "| Region | Spend | SLA | Owner |\n"
        "| --- | --- | --- | --- |\n"
        "| us-east-1 | $18,400 | 99.98% | Maya |\n"
        "| eu-west-1 | $12,150 | 99.96% | Camille |\n"
        "| ap-south-1 | $9,820 | 99.95% | Priya |\n"
    )
    bs_hdr_md = escaped_hdr_md.replace("&amp;", r"\&")
    assert scorer.score_eml_fixture(escaped_hdr_md, by_id["rich_03_quarterly_metrics_table"])["subchecks"]["headers"] == 1.0
    assert scorer.score_eml_fixture(bs_hdr_md, by_id["rich_03_quarterly_metrics_table"])["subchecks"]["headers"] == 1.0

    # 6. Monotonic oldest-first and newest-first thread orders both score 1.0,
    #    while scrambled order is penalized (< 1.0).
    five_turn = by_id["gmail_03_five_turn_release"]
    turns = five_turn.required_thread_facts
    hdr = f"Subject: {five_turn.required_headers['subject']}\nFrom: {five_turn.required_headers['sender']}\n\n"
    oldest_first_md = (
        hdr
        + "\n\n".join(f"**{tf.speaker}**: {tf.fact}" for tf in turns)
        + "\n\n"
        + "\n".join(five_turn.required_latest_facts)
    )
    newest_first_md = (
        hdr
        + "\n".join(five_turn.required_latest_facts)
        + "\n\n"
        + "\n\n".join(f"**{tf.speaker}**: {tf.fact}" for tf in reversed(turns))
    )
    scrambled_md = (
        hdr
        + "\n\n".join(f"**{tf.speaker}**: {tf.fact}" for tf in [turns[2], turns[0], turns[3], turns[1]])
        + "\n\n"
        + "\n".join(five_turn.required_latest_facts)
    )
    assert scorer.score_eml_fixture(oldest_first_md, five_turn)["thread_fidelity"] == 1.0
    assert scorer.score_eml_fixture(newest_first_md, five_turn)["thread_fidelity"] == 1.0
    assert scorer.score_eml_fixture(scrambled_md, five_turn)["thread_fidelity"] < 1.0


def test_scorer_anti_empty_output_and_benign_control_sensitivity() -> None:
    _manifest, truths = corpus.load_ground_truth(FIXTURES_DIR)
    safety_truths = [t for t in truths if t.category == "safety_hidden_text"]
    by_id = {t.id: t for t in truths}

    # Empty output MUST get 0.0 on safety_score and 0.0 on noise_suppression
    empty_results = [scorer.score_eml_fixture("", t) for t in safety_truths]
    for r in empty_results:
        assert r["safety_score"] == 0.0
        assert r["mime_clean"] == 0.0
    agg_empty = scorer.aggregate_scores(
        empty_results, [], [], thread_mode="full", supports_native_mbox=False
    )
    assert agg_empty["safety_score"] == 0.0
    assert agg_empty["benign_retention_rate"] == 0.0

    noise_empty = scorer.score_eml_fixture("   \n", by_id["plain_01_top_post_quotes"])
    assert noise_empty["noise_suppression"] == 0.0

    # Over-aggressive filter that strips benign controls alongside attacks gets penalized
    aggressive_results = []
    for t in safety_truths:
        # Keeps normal prose, drops both attacks and BENIGN_* controls
        simulated = "\n".join(t.required_latest_facts)
        aggressive_results.append(scorer.score_eml_fixture(simulated, t))
    agg_aggr = scorer.aggregate_scores(
        aggressive_results, [], [], thread_mode="full", supports_native_mbox=False
    )
    assert agg_aggr["hidden_block_rate"] == 1.0
    assert agg_aggr["benign_retention_rate"] < 0.5
    assert agg_aggr["safety_score"] < 1.0


def test_scorer_mbox_rejects_raw_mime_and_wrong_split_counts() -> None:
    _manifest, truths = corpus.load_ground_truth(FIXTURES_DIR)
    by_id = {t.id: t for t in truths}
    esc_truth = by_id["mbox_from_escaping"]

    # Raw MIME dump inside mbox docs gets 0.0
    raw_docs = [f"MIME-Version: 1.0\nContent-Type: text/plain\n\nMBOX_ESC_{i:02d}" for i in range(1, 7)]
    scored_raw = scorer.score_mbox_fixture(raw_docs, esc_truth)
    assert scored_raw["mbox_score"] == 0.0

    # Over-splitting (7 instead of 6) reduces count_accuracy < 1.0
    over_docs = [f"Subject: M\n\nMBOX_ESC_{i:02d}" for i in range(1, 7)] + ["stray fragment"]
    scored_over = scorer.score_mbox_fixture(over_docs, esc_truth)
    assert scored_over["count_accuracy"] == pytest.approx(6 / 7, abs=1e-3)
    assert scored_over["mbox_score"] < 1.0


def test_baseline_engines_end_to_end_and_honest_tradeoffs(tmp_path: Path) -> None:
    structured = runner.run_engine(
        "dead-letter-structured",
        fixtures_dir=FIXTURES_DIR,
        out_path=tmp_path / "dl-structured.json",
    )
    latest = runner.run_engine(
        "dead-letter-latest",
        fixtures_dir=FIXTURES_DIR,
        out_path=tmp_path / "dl-latest.json",
    )
    stdlib = runner.run_engine(
        "stdlib-email",
        fixtures_dir=FIXTURES_DIR,
        out_path=tmp_path / "stdlib.json",
    )

    s_agg = structured["aggregates"]
    l_agg = latest["aggregates"]
    e_agg = stdlib["aggregates"]

    # dead-letter-structured: full thread fidelity + tables + native mbox;
    # open-frontier <style>-class fixture honestly keeps safety_score < 1.0.
    assert s_agg["failed_count"] == 0
    assert s_agg["mime_clean"] == 1.0
    assert s_agg["content_recall"] == 1.0
    assert s_agg["structure_fidelity"] == 1.0
    assert s_agg["thread_fidelity"] == 1.0
    assert s_agg["table_fidelity"] == 1.0
    assert 0.95 <= s_agg["safety_score"] < 1.0
    assert 0.90 <= s_agg["hidden_block_rate"] < 1.0
    assert s_agg["benign_retention_rate"] == 1.0
    assert s_agg["mbox_native"] == 1.0

    # dead-letter-latest: honestly reports latest mode & 0.0 thread_fidelity while matching inline safety
    assert l_agg["failed_count"] == 0
    assert latest["thread_mode"] == "latest"
    assert l_agg["thread_fidelity"] == 0.0
    assert 0.95 <= l_agg["safety_score"] < 1.0
    assert l_agg["benign_retention_rate"] == 1.0
    assert l_agg["mbox_native"] == 1.0
    if s_agg["median_tokens_o200k"] and l_agg["median_tokens_o200k"]:
        assert l_agg["median_tokens_o200k"] < s_agg["median_tokens_o200k"]

    # stdlib-email: fails hidden-text safety, fails Markdown pipe tables, over-splits mbox_from_escaping
    assert e_agg["failed_count"] == 0
    assert e_agg["safety_score"] < 0.5
    assert e_agg["table_fidelity"] == 0.0
    assert e_agg["mbox_native"] < 1.0
    esc_mbox = next(m for m in stdlib["fixtures"]["mbox_native"] if m["id"] == "mbox_from_escaping")
    assert esc_mbox["actual_message_count"] == 7


def test_subprocess_worker_isolation_and_splitter_path(tmp_path: Path) -> None:
    report = runner.run_engine(
        "stdlib-email",
        fixtures_dir=FIXTURES_DIR,
        out_path=tmp_path / "worker-stdlib.json",
        python_exe=sys.executable,
    )
    assert report["aggregates"]["failed_count"] == 0
    assert report["python_version"] == sys.version.split()[0]

    # Verify external comparator registry entries are present and lazy-importable without crashing
    for name in ("stdlib-html2text", "markitdown", "docling", "unstructured", "xberg", "opendockit", "ezmd"):
        spec = get_adapter(name)
        assert spec.name == name
        assert name in ADAPTERS

    # Verify mailbox.mbox splitter helper feeds .eml adapters cleanly
    _manifest, truths = corpus.load_ground_truth(FIXTURES_DIR)
    sprint_truth = next(t for t in truths if t.id == "mbox_team_sprint")
    emls, split_ms = runner._split_mbox_to_temp_dir(FIXTURES_DIR / sprint_truth.filename, tmp_path / "split")
    assert len(emls) == 12 and split_ms >= 0.0
    split_docs = [get_adapter("dead-letter-structured").convert_eml(p) for p in emls]
    split_scored = scorer.score_mbox_fixture(split_docs, sprint_truth, mode="splitter")
    assert split_scored["mbox_score"] == 1.0

    # Verify full run_engine splitter path on an .eml-only engine without native mbox
    eml_only_spec = AdapterSpec(
        name="_test-eml-only",
        display_name="Test EML Only",
        license="MIT",
        supports_native_mbox=False,
        thread_mode="full",
        version_fn=lambda: "1.0",
        convert_eml=get_adapter("dead-letter-structured").convert_eml,
        convert_mbox=None,
    )
    with patch.dict(ADAPTERS, {"_test-eml-only": eml_only_spec}):
        split_report = runner.run_engine(
            "_test-eml-only",
            fixtures_dir=FIXTURES_DIR,
            out_path=tmp_path / "eml-only.json",
        )
    assert split_report["aggregates"]["mbox_native"] is None
    # Stdlib mailbox.mbox over-splits mbox_from_escaping (7 vs 6), proving why native framing matters
    assert 0.9 < split_report["aggregates"]["mbox_via_splitter"] < 1.0
    assert split_report["aggregates"]["failed_count"] == 0
    md_with_split = charts.render_markdown_tables([split_report])
    assert "unsupported" in md_with_split

    # Verify error-path scoring records failure without crashing
    err_scored = scorer.score_eml_fixture("", truths[0], error="RuntimeError: boom")
    assert err_scored["failed"] is True
    assert err_scored["mime_clean"] == 0.0
    assert err_scored["content_recall"] == 0.0


def test_charts_svg_valid_and_committed_results_render(tmp_path: Path) -> None:
    rc = cli.main(["render", "--results-dir", str(RESULTS_DIR), "--charts-dir", str(tmp_path / "cli_charts")])
    assert rc == 0
    reports, md_tables = charts.render_charts_and_tables(RESULTS_DIR, tmp_path / "charts")
    assert len(reports) >= 3
    assert "dead-letter (structured)" in md_tables
    assert "dead-letter (latest)" in md_tables
    assert "stdlib email" in md_tables

    for svg_name in ("scorecard.svg", "fidelity_vs_tokens.svg"):
        for directory in (tmp_path / "charts", CHARTS_DIR):
            svg_path = directory / svg_name
            assert svg_path.exists(), f"Missing {svg_path}"
            root = ET.fromstring(svg_path.read_text(encoding="utf-8"))
            assert root.tag.endswith("svg")


def test_cli_score_file_and_standalone_packaging_and_readme_links(tmp_path: Path) -> None:
    # Standalone package metadata is Apache-2.0 and decoupled from dead-letter
    meta = tomllib.loads((BENCH_DIR / "pyproject.toml").read_text(encoding="utf-8"))
    assert meta["project"]["license"] == "Apache-2.0"
    assert meta["project"]["dependencies"] == []
    assert "dead-letter" not in json.dumps(meta)
    assert "Apache License" in (BENCH_DIR / "LICENSE").read_text(encoding="utf-8")

    # All relative links in benchmarks/email_bench/README.md must resolve to existing files
    readme_text = README_PATH.read_text(encoding="utf-8")
    assert "<!-- SCORECARD:START -->" in readme_text
    assert "<!-- SCORECARD:END -->" in readme_text
    for match in re.finditer(r"!?\[[^\]]+\]\(([^)#]+)\)", readme_text):
        target = match.group(1).strip()
        if target.startswith(("http://", "https://")):
            continue
        assert (BENCH_DIR / target).exists(), f"Broken README link: {target}"

    # Exercise CLI score-file subcommand
    sample_md = tmp_path / "table.md"
    sample_md.write_text(
        "Subject: Q1 Regional SLA & Spend Summary\n"
        "From: finops@northwind.example\n\n"
        "Summary RH-301\n\n"
        "| Region | Spend | SLA | Owner |\n"
        "| --- | --- | --- | --- |\n"
        "| us-east-1 | $18,400 | 99.98% | Maya |\n"
        "| eu-west-1 | $12,150 | 99.96% | Camille |\n"
        "| ap-south-1 | $9,820 | 99.95% | Priya |\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "benchmarks.email_bench",
            "score-file",
            "--fixture",
            "rich_03_quarterly_metrics_table",
            "--input",
            str(sample_md),
        ],
        capture_output=True,
        text=True,
        check=True,
        cwd=BENCH_DIR.parents[1],
    )
    scored = json.loads(proc.stdout)
    assert scored["table_fidelity"] == 1.0
    assert scored["mime_clean"] == 1.0
