"""Contracts for the independently authored external corpus track (benchmarks/email_bench/external/)."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[2]
with patch.object(sys, "path", [str(ROOT), *sys.path]):
    from benchmarks.email_bench import cli, external as ext

EXTERNAL_DIR = ROOT / "benchmarks" / "email_bench" / "external"
PINNED = {
    "mailatlas": "8ca5cfb37fa836dcc0f61030c472f0daa5f78ec4",
    "stalwart": "e296401e8a91aabf96e8689e3ff9e5eec44d376a",
    "quotequail": "16a6f5f25302e0c3868367000dac16a5ce829f89",
    "talon": "44d1fa5e5b511734f9ed2eeb727dc57218446c22",
}


def _truths() -> dict[str, dict[str, Any]]:
    return {t["id"]: t for t in ext.load_external_truth(EXTERNAL_DIR)}


@pytest.fixture
def ext_copy(tmp_path: Path) -> Path:
    target = tmp_path / "external"
    shutil.copytree(EXTERNAL_DIR, target)
    return target


# --- Committed tree ----------------------------------------------------------


def test_committed_external_tree_passes_offline_check() -> None:
    assert ext.check_external(EXTERNAL_DIR) == []


def test_cli_external_check_rescore_and_render_are_clean(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["external", "check"]) == 0
    assert cli.main(["external", "rescore", "--check"]) == 0
    assert cli.main(["external", "render", "--check"]) == 0
    capsys.readouterr()


def test_external_check_runs_without_site_packages() -> None:
    # -S: no site-packages, as on the pure-stdlib Windows CI job.
    proc = subprocess.run(
        [sys.executable, "-S", "-m", "benchmarks.email_bench", "external", "check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_provenance_pins_curated_fixture_set() -> None:
    prov = ext.load_provenance(EXTERNAL_DIR)
    assert {name: src["commit"] for name, src in prov["sources"].items()} == PINNED
    fixtures = prov["fixtures"]
    assert len(fixtures) == 34
    tracks = [e["track"] for e in fixtures]
    assert tracks.count("native_eml") == 14
    assert tracks.count("native_mbox") == 1
    assert tracks.count("wrapped_html") == 19
    by_source = {s: sum(1 for e in fixtures if e["source"] == s) for s in ext.SOURCES}
    assert by_source == {"mailatlas": 4, "stalwart": 11, "quotequail": 9, "talon": 10}
    for e in fixtures:
        assert e["license"] in ext.ALLOWED_LICENSES
        assert e["commit"] == PINNED[e["source"]]
        assert e["origin_evidence"]
        if e["track"] == "wrapped_html":
            assert e["upstream_copy"].startswith(f"upstream/{e['source']}/")
        else:
            assert e["upstream_sha256"] == e["fixture_sha256"], "native fixtures are byte-for-byte upstream"
    excluded = {x["source"].split()[0] for x in prov["excluded_candidates"]}
    assert {"github/email_reply_parser", "mailgun/talon", "stalwartlabs/mail-parser"} <= excluded
    assert {"postalsys/synthetic-email-corpus", "docling-project/docling"} <= excluded
    # Quotequail's *_unwrapped*.html expected-output snapshots are not fixtures.
    assert not any("unwrapped" in e["upstream_path"] for e in fixtures)


def test_upstream_derived_labels() -> None:
    t = _truths()
    assert t["stalwart_multipart_basic"]["required_body_texts"] == ["hello", "x"]
    fold = t["stalwart_fold_after_parameter_equals"]
    assert fold["required_body_texts"] == []
    assert fold["required_attachments"] == ["logo.png"]
    assert fold["required_headers"] == {"sender": "a@example.com"}
    assert "inner body" in t["stalwart_mixed_message"]["required_body_texts"]
    assert "inner body" in t["stalwart_nested_encoded_message"]["required_body_texts"]
    assert "nested body" in t["stalwart_nested_inline_message"]["required_body_texts"]
    assert t["stalwart_mixed_pdf"]["required_headers"] == {}
    assert t["mailatlas_demo"]["expected_message_count"] == 2
    assert t["talon_gmail"]["upstream_reply_texts"] == ["Hi. I am fine.", "Thanks,", "Alex"]
    gmail = t["quotequail_gmail_reply"]
    assert gmail["upstream_signature_texts"] == ["John Doe", "Senior Director", "Some Company"]
    assert gmail["upstream_quoted_speaker"] == "Foo Bar <foo@bar.example>"
    for fid in ("quotequail_mailru_forward", "quotequail_thunderbird_forward"):
        assert t[fid]["message_kind"] == "forward"
        assert t[fid]["upstream_reply_texts"] == []
    kinds = [x["message_kind"] for x in t.values() if x["track"] == "wrapped_html"]
    assert kinds.count("reply") == 14 and kinds.count("forward") == 5


def test_committed_reports_have_no_composite_or_safety() -> None:
    forbidden = {"composite_score", "headline_ci95", "safety_score"}

    def keys(obj: Any) -> set[str]:
        if isinstance(obj, dict):
            return set(obj) | set().union(*(keys(v) for v in obj.values()))
        if isinstance(obj, list):
            return set().union(*(keys(v) for v in obj)) if obj else set()
        return set()

    reports = ext.load_external_reports(EXTERNAL_DIR)
    assert [r["engine"] for r in reports] == list(ext.BUILTIN_ENGINES)
    for report in reports:
        assert report["schema"] == ext.REPORT_SCHEMA
        assert not keys(report) & forbidden
        latest = report["thread_mode"] == "latest"
        wrapped = report["aggregates"]["wrapped_html"]
        assert (wrapped["quote_isolation"] is None) == (not latest)
        assert (wrapped["turn_separation"] is None) == latest


# --- Wrapper -----------------------------------------------------------------


def test_wrap_html_as_eml_is_exact_and_neutral() -> None:
    raw = b"<p>caf\xc3\xa9\r\n</p>"
    wrapped = ext.wrap_html_as_eml("demo_id", raw)
    assert wrapped == (
        b"From: External Fixture Sender <sender@external-bench.example>\n"
        b"To: External Fixture Recipient <recipient@external-bench.example>\n"
        b"Date: Mon, 01 Jan 2024 12:00:00 +0000\n"
        b"Subject: External Quote Fixture demo_id\n"
        b"Message-ID: <demo_id@external-bench.example>\n"
        b"MIME-Version: 1.0\n"
        b'Content-Type: text/html; charset="utf-8"\n'
        b"Content-Transfer-Encoding: 8bit\n"
        b"\n" + raw
    )
    with pytest.raises(ValueError):
        ext.wrap_html_as_eml("../escape", raw)


# --- Audit failure modes -----------------------------------------------------


def test_check_detects_tampered_fixture(ext_copy: Path) -> None:
    path = ext_copy / "fixtures" / "talon_gmail.eml"
    path.write_bytes(path.read_bytes().replace(b"Hi. I am fine.", b"Hi. I am FINE."))
    problems = ext.check_external(ext_copy)
    assert any("talon_gmail: fixture_sha256 mismatch" in p for p in problems)
    assert any("talon_gmail: fixture is not wrap_html_as_eml" in p for p in problems)


def test_check_detects_tampered_upstream_copy(ext_copy: Path) -> None:
    path = ext_copy / "upstream" / "quotequail" / "apple_reply.html"
    path.write_bytes(path.read_bytes() + b" ")
    problems = ext.check_external(ext_copy)
    assert any("quotequail_apple_reply: upstream_sha256 mismatch" in p for p in problems)


def test_check_detects_unlisted_files(ext_copy: Path) -> None:
    (ext_copy / "fixtures" / "extra.eml").write_bytes(b"Subject: x\n\nx\n")
    (ext_copy / "upstream" / "talon" / "extra.html").write_bytes(b"<p>x</p>")
    problems = ext.check_external(ext_copy)
    assert "fixtures/extra.eml: not listed in PROVENANCE.json" in problems
    assert "upstream/talon/extra.html: not listed in PROVENANCE.json" in problems


def test_check_detects_disallowed_strings_and_license_problems(ext_copy: Path) -> None:
    gt = ext_copy / "fixtures" / "ground_truth.json"
    data = json.loads(gt.read_text(encoding="utf-8"))
    data["fixtures"][0]["required_body_texts"].append("ping riak-users")
    gt.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    prov_path = ext_copy / "PROVENANCE.json"
    prov = json.loads(prov_path.read_text(encoding="utf-8"))
    prov["fixtures"][0]["license"] = "GPL-3.0"
    prov["fixtures"][1]["commit"] = "deadbeef"
    prov_path.write_text(json.dumps(prov, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    (ext_copy / "LICENSES" / "talon-Apache-2.0.txt").unlink()
    problems = ext.check_external(ext_copy)
    assert any("contains disallowed string 'riak-users'" in p for p in problems)
    assert any("license 'GPL-3.0' invalid" in p for p in problems)
    assert any("commit 'deadbeef' invalid" in p for p in problems)
    assert any("LICENSES/talon-Apache-2.0.txt missing" in p for p in problems)


def test_check_detects_crlf_metadata_and_readme_drift(ext_copy: Path) -> None:
    notice = ext_copy / "NOTICE"
    notice.write_bytes(notice.read_bytes().replace(b"\n", b"\r\n"))
    readme = ext_copy / "README.md"
    readme.write_bytes(readme.read_bytes() + b"\nhand edit\n")
    problems = ext.check_external(ext_copy)
    assert "NOTICE: has CR line endings" in problems
    assert "README.md: differs from `external render`" in problems


def test_check_detects_report_drift_and_outputs_tamper(ext_copy: Path) -> None:
    report_path = ext_copy / "results" / "stdlib-email.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    report["aggregates"]["native_eml"]["body_recall"] = 1.0
    report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    outputs = ext_copy / "results" / "outputs" / "dead-letter-latest.json"
    outputs.write_bytes(outputs.read_bytes().replace(b"Hi. I am fine.", b"Hi. I am fine!", 1))
    problems = ext.check_external(ext_copy)
    assert "results/stdlib-email.json: differs from a rescore of its saved outputs" in problems
    assert any(p.startswith("results/dead-letter-latest.json: cannot rescore") for p in problems)


def test_cli_external_check_exit_code_on_problem(ext_copy: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (ext_copy / "fixtures" / "extra.eml").write_bytes(b"x")
    assert cli.main(["external", "check", "--external-dir", str(ext_copy)]) == 1
    assert "not listed in PROVENANCE.json" in capsys.readouterr().out


# --- Header stripping and anti-loophole rules --------------------------------


@pytest.mark.parametrize(
    "output",
    [
        "From: a@example.com\nTo: b@example.com\nSubject: S\nDate: Mon, 1 Jan 2024\n",
        "---\nsubject: S\nsender: a\n---\n\n**From:** a\n**Subject:** S\n",
        "- **From**: a\n- **To**: b\n\n---\n",
        "| Field | Value |\n| --- | --- |\n| From | a |\n| Subject | S |\n",
        "# S\n\n**Date:** today\n",
    ],
)
def test_strip_rendered_headers_leaves_nothing_for_headers_only_output(output: str) -> None:
    assert ext.strip_rendered_headers(output, "S").strip() == ""


def test_strip_rendered_headers_keeps_body_and_non_subject_heading() -> None:
    out = "---\nsubject: S\n---\n\n# Other heading\n\nFrom the start, body.\n"
    assert ext.strip_rendered_headers(out, "S").startswith("# Other heading")
    assert "Body line" in ext.strip_rendered_headers("Subject: S\n\nBody line\nFrom: later\n", "S")


def test_headers_only_output_earns_no_body_or_reply_credit() -> None:
    t = _truths()
    native = t["stalwart_unstructured_fields"]
    out = "**Subject:** café au lait\n**From:** body\n"
    row = ext.score_native_eml(out, native)
    assert row["header_recall"] == 1.0
    assert row["body_recall"] == 0.0
    wrapped = t["talon_gmail"]
    headers_only = (
        "**From:** Hi. I am fine.\n**To:** Thanks,\n**Subject:** External Quote Fixture talon_gmail\n**Date:** Alex\n"
    )
    for mode in ("full", "latest"):
        assert ext.score_wrapped_html(headers_only, wrapped, thread_mode=mode)["reply_recall"] == 0.0


def test_empty_output_scores_zero_never_vacuous_one() -> None:
    t = _truths()
    row = ext.score_wrapped_html("", t["talon_gmail"], thread_mode="latest")
    assert row["reply_recall"] == 0.0
    assert row["quote_isolation"] == 0.0
    assert row["mime_clean"] == 0.0
    full = ext.score_wrapped_html("", t["talon_gmail"], thread_mode="full")
    assert full["quoted_recall"] == 0.0 and full["turn_separation"] == 0.0
    native = ext.score_native_eml("", t["mailatlas_inline_chart"])
    assert native["body_recall"] == 0.0 and native["header_recall"] == 0.0 and native["attachment_recall"] == 0.0


def test_quote_isolation_requires_recalled_reply() -> None:
    truth = _truths()["talon_gmail"]
    unrelated = "Nothing from the message survives here.\n"
    row = ext.score_wrapped_html(unrelated, truth, thread_mode="latest")
    assert row["reply_recall"] == 0.0
    assert row["quote_isolation"] == 0.0
    assert "no_reply_recalled" in row["misses"]["gates"]
    clean = ext.score_wrapped_html("Hi. I am fine.\n\nThanks,\nAlex\n", truth, thread_mode="latest")
    assert clean["reply_recall"] == 1.0 and clean["quote_isolation"] == 1.0
    leaky = ext.score_wrapped_html(
        "Hi. I am fine.\n\nThanks,\nAlex\n\n> Hello! How are you?\n> Thanks,\n> Sasha.\n", truth, thread_mode="latest"
    )
    assert leaky["quote_isolation"] == 0.0
    # "Thanks," is in both the reply and the quote, so it never counts as a leak.
    assert leaky["misses"]["quoted_leaked"] == ["Hello! How are you?", "Sasha."]


def test_raw_mime_passthrough_zeroes_recall() -> None:
    t = _truths()
    raw = (EXTERNAL_DIR / "fixtures" / "mailatlas_market_map.eml").read_text(encoding="utf-8")
    row = ext.score_native_eml(raw, t["mailatlas_market_map"])
    assert row["mime_clean"] == 0.0
    assert row["header_recall"] == 0.0 and row["body_recall"] == 0.0
    assert "raw_mime_passthrough" in row["misses"]["gates"]
    wrapped_raw = (EXTERNAL_DIR / "fixtures" / "talon_gmail.eml").read_text(encoding="utf-8")
    assert ext.score_wrapped_html(wrapped_raw, t["talon_gmail"], thread_mode="full")["reply_recall"] == 0.0


def test_not_applicable_axes_are_none() -> None:
    t = _truths()
    fold = ext.score_native_eml("logo.png from a@example.com", t["stalwart_fold_after_parameter_equals"])
    assert fold["body_recall"] is None and fold["attachment_recall"] == 1.0 and fold["header_recall"] == 1.0
    pdf = ext.score_native_eml("text", t["stalwart_mixed_pdf"])
    assert pdf["header_recall"] is None and pdf["attachment_recall"] is None and pdf["body_recall"] == 1.0
    fwd = t["quotequail_thunderbird_forward"]
    latest = ext.score_wrapped_html("Dear John,\n\nThis is a test.\n", fwd, thread_mode="latest")
    assert latest["reply_recall"] is None and latest["quote_isolation"] is None
    assert latest["quoted_recall"] == 1.0
    full = ext.score_wrapped_html("Dear John,\n\nThis is a test.\n", fwd, thread_mode="full")
    assert full["turn_separation"] is None and full["quote_isolation"] is None


def test_turn_separation_reuses_block_structure_logic() -> None:
    truth = _truths()["quotequail_apple_reply"]
    separated = "Foo\n\nBar\n\n## Earlier message\n\nOn 2016-03-25, John Doe wrote:\n\n> Some **important** email\n"
    assert ext.score_wrapped_html(separated, truth, thread_mode="full")["turn_separation"] == 1.0
    run_on = "Foo Bar Some important email\n"
    assert ext.score_wrapped_html(run_on, truth, thread_mode="full")["turn_separation"] == 0.0


def test_labels_match_whole_words_after_markdown_normalization() -> None:
    norm = ext._match_norm("**Alexander** L wrote:\n> Some *important* email\\\n> Thanks,")
    assert not ext.contains_label(norm, "Alex")
    assert ext.contains_label(norm, "Some important email")
    assert ext.contains_label(norm, "Thanks,")
    alt = _truths()["stalwart_alternative_related_image"]
    assert ext.score_native_eml("html", alt)["body_recall"] == 1.0
    assert ext.score_native_eml("plain", alt)["body_recall"] == 1.0
    assert ext.score_native_eml("neither", alt)["body_recall"] == 0.0


def test_aggregates_report_denominators_and_none() -> None:
    agg = ext.aggregate_external([], [], [], [])
    assert agg["native_eml"]["body_recall"] is None and agg["native_eml"]["body_recall_n"] == 0
    assert agg["wrapped_html"]["quote_isolation"] is None
    assert agg["native_mbox"] == {"fixture_count": 0, "mbox_native": None, "mbox_splitter": None}
    assert agg["median_tokens_o200k"] is None and agg["latency"] == {"median_ms": None}
