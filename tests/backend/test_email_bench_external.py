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
    from benchmarks.email_bench import adapters, cli, external as ext, scorer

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
    expected_engines = list(ext.BUILTIN_ENGINES) + sorted(
        name for name, spec in adapters.ADAPTERS.items() if spec.requires
    )
    assert [r["engine"] for r in reports] == expected_engines
    for report in reports:
        assert report["schema"] == ext.REPORT_SCHEMA
        assert report["tokenizer"] == "o200k_base"
        assert report["aggregates"]["median_tokens_o200k"] is not None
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


# --- Review repairs (F1-F16): one regression per finding -----------------------

EML_FIXTURES = sorted(p.name for p in (EXTERNAL_DIR / "fixtures").glob("*.eml"))


def _write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")


def _rebind_outputs(ext_dir: Path, engine: str, mutate: Any) -> tuple[Path, Path]:
    """Mutate a saved-outputs payload and re-bind its SHA-256 into the report, as a forger would."""
    from benchmarks.email_bench.runner import serialize_outputs

    report_path = ext_dir / "results" / f"{engine}.json"
    outputs_path = ext_dir / "results" / "outputs" / f"{engine}.json"
    saved = json.loads(outputs_path.read_text(encoding="utf-8"))
    mutate(saved)
    data = serialize_outputs(saved)
    outputs_path.write_bytes(data)
    report = json.loads(report_path.read_text(encoding="utf-8"))
    report["outputs_sha256"] = ext._sha256(data)
    _write_json(report_path, report)
    return report_path, outputs_path


def test_f1_turn_separation_requires_whole_word_reply_and_quote_anchors() -> None:
    truth = _truths()["quotequail_apple_reply"]
    lone = ext.score_wrapped_html("> Some important emails\n", truth, thread_mode="full")
    assert lone["reply_recall"] == 0.0 and lone["quoted_recall"] == 0.0
    assert lone["turn_separation"] == 0.0
    quote_only = ext.score_wrapped_html("> Some important email\n", truth, thread_mode="full")
    assert quote_only["reply_recall"] == 0.0 and quote_only["turn_separation"] == 0.0
    separated = "Foo\n\nBar\n\n## Earlier message\n\nOn 2016-03-25, John Doe wrote:\n\n> Some `important` email\n"
    row = ext.score_wrapped_html(separated, truth, thread_mode="full")
    assert row["quoted_recall"] == 1.0 and row["turn_separation"] == 1.0
    assert ext.strip_inline_emphasis("a `b` c\n---\nd **e**") == "a b c\n---\nd e"


@pytest.mark.parametrize("filename", EML_FIXTURES)
def test_f2_verbatim_raw_eml_scores_zero_everywhere(filename: str) -> None:
    raw = (EXTERNAL_DIR / "fixtures" / filename).read_bytes()
    truth = next(t for t in _truths().values() if t["filename"] == filename)
    text = raw.decode("utf-8", errors="replace")
    if truth["track"] == "native_eml":
        rows = [ext.score_native_eml(text, truth, raw_fixture=raw)]
        axes = ext.NATIVE_AXES
    else:
        rows = [ext.score_wrapped_html(text, truth, thread_mode=m, raw_fixture=raw) for m in ("full", "latest")]
        axes = ext.WRAPPED_AXES
    for row in rows:
        assert row["mime_clean"] == 0.0
        assert ext.GATE_RAW_MIME in row["misses"]["gates"]
        assert all(row[axis] in (None, 0.0) for axis in axes), row


def test_f2_rfc2047_headers_and_score_all_raw_fixture_gate() -> None:
    t = _truths()
    raw = (EXTERNAL_DIR / "fixtures" / "stalwart_unstructured_fields.eml").read_text(encoding="utf-8")
    row = ext.score_native_eml(raw, t["stalwart_unstructured_fields"])
    assert row["mime_clean"] == 0.0 and row["header_recall"] == 0.0 and row["body_recall"] == 0.0
    # _score_all reads each fixture's bytes itself: verbatim passthrough is caught for every .eml.
    truths = list(t.values())
    outputs = {
        f"eml::{x['id']}": {
            "ok": True,
            "output": (EXTERNAL_DIR / "fixtures" / x["filename"]).read_bytes().decode("utf-8", errors="replace"),
            "error": None,
        }
        for x in truths
        if x["track"] != "native_mbox"
    }
    fixtures, _ = ext._score_all(
        EXTERNAL_DIR,
        truths,
        outputs,
        thread_mode="full",
        supports_native_mbox=False,
        splitter_ids={},
        latency=lambda _tid: 0.0,
        tokens=lambda _fid, _res: None,
    )
    for track, axes in (("native_eml", ext.NATIVE_AXES), ("wrapped_html", ext.WRAPPED_AXES)):
        for r in fixtures[track]:
            assert all(r[axis] in (None, 0.0) for axis in axes), r


@pytest.mark.parametrize("header_block", ["Field | Value\n--- | ---\nFrom | Alex\n", "1. **From:** Alex\n"])
def test_f3_pipeless_tables_and_ordered_list_headers_are_stripped(header_block: str) -> None:
    truth = _truths()["talon_gmail"]
    assert ext.strip_rendered_headers(header_block, truth["subject"]).strip() == ""
    row = ext.score_wrapped_html(header_block, truth, thread_mode="latest")
    assert row["reply_recall"] == 0.0
    assert row["quote_isolation"] == 0.0


def test_f4_quote_isolation_needs_a_distinctive_reply_line() -> None:
    truth = _truths()["talon_gmail"]
    row = ext.score_wrapped_html("> Thanks,", truth, thread_mode="latest")
    assert row["quote_isolation"] == 0.0
    assert ext.GATE_NO_REPLY in row["misses"]["gates"]
    assert ext.distinctive_reply_texts(truth) == ["Hi. I am fine.", "Alex"]


def test_f5_literal_intraword_underscores_are_preserved() -> None:
    truth = _truths()["stalwart_fold_after_parameter_equals"]
    assert ext.score_native_eml("lo_go.png", truth)["attachment_recall"] == 0.0
    assert ext._match_norm("lo_go.png and **bold** and _em_ and `code`") == "lo_go.png and bold and em and code"
    assert ext.score_native_eml("`logo.png`", truth)["attachment_recall"] == 1.0


def test_f6_header_and_speaker_addresses_match_on_boundaries() -> None:
    t = _truths()
    fold = t["stalwart_fold_after_parameter_equals"]
    assert ext.score_native_eml("a@example.com.invalid", fold)["header_recall"] == 0.0
    assert ext.score_native_eml("xa@example.com", fold)["header_recall"] == 0.0
    assert ext.score_native_eml("Sender: <A@Example.com>.", fold)["header_recall"] == 1.0
    norm = ext._match_norm("On Monday, a@example.com.invalid wrote:")
    assert not ext._speaker_found(norm, "Alexander L <a@example.com>")
    assert ext._speaker_found(ext._match_norm("a@example.com wrote:"), "Alexander L <a@example.com>")


def test_f7_provenance_paths_cannot_escape_external_dir(
    ext_copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = ext_copy.parent / "outside"
    outside.mkdir()
    (outside / "secret.eml").write_bytes(b"riak-users\n")
    (outside / "secret.html").write_bytes(b"<p>riak-users</p>")
    (outside / "secret.txt").write_bytes(b"license")
    prov_path = ext_copy / "PROVENANCE.json"
    prov = json.loads(prov_path.read_text(encoding="utf-8"))
    native = next(e for e in prov["fixtures"] if e["track"] == "native_eml")
    wrapped = next(e for e in prov["fixtures"] if e["track"] == "wrapped_html")
    native["fixture"] = "fixtures/../../outside/secret.eml"
    wrapped["upstream_copy"] = "upstream/../../outside/secret.html"
    wrapped["license_files"] = ["LICENSES/../../outside/secret.txt"]
    _write_json(prov_path, prov)

    root = ext_copy.resolve()
    reads: list[Path] = []
    real_read_bytes = Path.read_bytes

    def guarded_read_bytes(self: Path) -> bytes:
        reads.append(self.resolve())
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", guarded_read_bytes)
    problems = ext.check_external(ext_copy)
    monkeypatch.undo()
    assert reads and all(r.is_relative_to(root) for r in reads), [r for r in reads if not r.is_relative_to(root)]
    assert any(f"{native['id']}: fixture 'fixtures/../../outside/secret.eml' is not a path inside fixtures/" in p for p in problems)
    assert any(f"{wrapped['id']}: upstream copy 'upstream/../../outside/secret.html' is not a path inside" in p for p in problems)
    assert any(f"{wrapped['id']}: license file 'LICENSES/../../outside/secret.txt' is not a path inside" in p for p in problems)
    assert not any("outside" in p and "disallowed" in p for p in problems)
    for rel, sub in (("fixtures/a/../../x", "fixtures"), ("/etc/passwd", "fixtures"), ("fixtures\\x", "fixtures"), ("", "fixtures")):
        assert ext._contained_path(ext_copy, rel, sub) is None
    assert ext._contained_path(ext_copy, "fixtures/talon_gmail.eml", "fixtures") is not None


def test_f8_forbidden_keys_are_rejected_by_rescore_and_check(ext_copy: Path) -> None:
    report_path = ext_copy / "results" / "stdlib-email.json"
    outputs_path = ext_copy / "results" / "outputs" / "stdlib-email.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    report["composite_score"] = 1.0
    report["aggregates"]["native_eml"]["safety_score"] = 1.0
    _write_json(report_path, report)
    with pytest.raises(ValueError, match="forbidden key"):
        ext.rescore_external_report(report_path, outputs_path, ext_copy)
    problems = ext.check_external(ext_copy)
    assert "results/stdlib-email.json: forbidden key(s) ['composite_score', 'safety_score']" in problems


def test_f9_saved_token_counts_are_validated(ext_copy: Path) -> None:
    def tamper(saved: dict[str, Any]) -> None:
        saved["tokens_o200k"]["talon_gmail"] = -7

    report_path, outputs_path = _rebind_outputs(ext_copy, "stdlib-email", tamper)
    with pytest.raises(ValueError, match="-7"):
        ext.rescore_external_report(report_path, outputs_path, ext_copy)

    def tamper_bool(saved: dict[str, Any]) -> None:
        saved["tokens_o200k"]["talon_gmail"] = True

    report_path, outputs_path = _rebind_outputs(ext_copy, "stdlib-email", tamper_bool)
    with pytest.raises(ValueError, match="non-negative integer"):
        ext.rescore_external_report(report_path, outputs_path, ext_copy)


def test_f9_tokens_and_modes_come_from_hashed_outputs(ext_copy: Path) -> None:
    saved = json.loads((ext_copy / "results" / "outputs" / "stdlib-email.json").read_text(encoding="utf-8"))
    for key in ("thread_mode", "supports_native_mbox", "tokens_o200k", "splitter_ids"):
        assert key in saved
    report_path = ext_copy / "results" / "stdlib-email.json"
    outputs_path = ext_copy / "results" / "outputs" / "stdlib-email.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    report["supports_native_mbox"] = not report["supports_native_mbox"]
    _write_json(report_path, report)
    with pytest.raises(ValueError, match="supports_native_mbox"):
        ext.rescore_external_report(report_path, outputs_path, ext_copy)
    report["supports_native_mbox"] = not report["supports_native_mbox"]
    report["thread_mode"] = "latest" if report["thread_mode"] == "full" else "full"
    _write_json(report_path, report)
    with pytest.raises(ValueError, match="thread_mode"):
        ext.rescore_external_report(report_path, outputs_path, ext_copy)
    # A token count edited in the report (not the hashed outputs) does not survive rescore.
    report["thread_mode"] = saved["thread_mode"]
    report["fixtures"]["wrapped_html"][0]["tokens_o200k"] = 123456
    _write_json(report_path, report)
    fresh = ext.rescore_external_report(report_path, outputs_path, ext_copy)
    row = fresh["fixtures"]["wrapped_html"][0]
    assert row["tokens_o200k"] == saved["tokens_o200k"][row["id"]]


def test_f10_zero_part_splitter_attempt_survives_rescore_as_zero(ext_copy: Path) -> None:
    def no_native_mbox(saved: dict[str, Any]) -> None:
        saved["supports_native_mbox"] = False
        saved["splitter_ids"] = {"mailatlas_demo": []}
        saved["outputs"] = {k: v for k, v in saved["outputs"].items() if not k.startswith("mbox_native::")}

    report_path, outputs_path = _rebind_outputs(ext_copy, "stdlib-email", no_native_mbox)
    report = json.loads(report_path.read_text(encoding="utf-8"))
    report["supports_native_mbox"] = False
    _write_json(report_path, report)
    fresh = ext.rescore_external_report(report_path, outputs_path, ext_copy)
    assert fresh["fixtures"]["mbox_native"] == []
    [row] = fresh["fixtures"]["mbox_via_splitter"]
    assert row["id"] == "mailatlas_demo" and row["mbox_score"] == 0.0
    assert fresh["aggregates"]["native_mbox"]["mbox_splitter"] == 0.0


@pytest.mark.parametrize("where", ["origin_evidence", "notice"])
def test_f11_notice_and_provenance_strings_are_scanned(ext_copy: Path, where: str) -> None:
    if where == "notice":
        notice = ext_copy / "NOTICE"
        notice.write_text(notice.read_text(encoding="utf-8") + "see riak-users\n", encoding="utf-8", newline="\n")
        expected = "NOTICE: contains disallowed string 'riak-users'"
    else:
        prov_path = ext_copy / "PROVENANCE.json"
        prov = json.loads(prov_path.read_text(encoding="utf-8"))
        prov["fixtures"][2]["origin_evidence"] += " (riak-users)"
        _write_json(prov_path, prov)
        expected = "PROVENANCE.json: fixtures[2].origin_evidence (value) contains disallowed string 'riak-users'"
    assert expected in ext.check_external(ext_copy)


def test_f11_excluded_candidate_reasons_may_name_rejected_strings() -> None:
    prov = ext.load_provenance(EXTERNAL_DIR)
    assert any("riak-users" in x["reason"] for x in prov["excluded_candidates"])
    assert not any("disallowed" in p for p in ext.check_external(EXTERNAL_DIR))


@pytest.mark.parametrize("field", ["license_files", "repository"])
def test_f12_fixture_repository_and_license_files_match_source(ext_copy: Path, field: str) -> None:
    prov_path = ext_copy / "PROVENANCE.json"
    prov = json.loads(prov_path.read_text(encoding="utf-8"))
    entry = next(e for e in prov["fixtures"] if e["source"] == "stalwart")
    entry[field] = prov["sources"]["talon"][field]
    _write_json(prov_path, prov)
    problems = ext.check_external(ext_copy)
    assert any(p.startswith(f"{entry['id']}: {field} ") and "differ" in p for p in problems), problems


def test_f13_missing_ground_truth_is_reported_not_raised(ext_copy: Path) -> None:
    gt = ext_copy / "fixtures" / "ground_truth.json"
    data = json.loads(gt.read_text(encoding="utf-8"))
    data["fixtures"] = [t for t in data["fixtures"] if t["id"] != "talon_gmail"]
    _write_json(gt, data)
    with pytest.raises(ValueError, match="missing ground truth for fixture 'talon_gmail'"):
        ext.render_external_readme(ext_copy)
    problems = ext.check_external(ext_copy)
    assert "README.md: cannot render: missing ground truth for fixture 'talon_gmail'" in problems


@pytest.mark.parametrize("command", [["check"], ["rescore", "--check"], ["render", "--check"], ["run", "--builtins"]])
def test_f14_missing_external_dir_exits_cleanly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: list[str]
) -> None:
    missing = tmp_path / "no-such-external"
    assert cli.main(["external", *command, "--external-dir", str(missing)]) == 2
    err = capsys.readouterr().err
    assert f"{missing} not found; the external corpus track lives in a repository checkout" in err
    assert "--external-dir DIR" in err and "Traceback" not in err


def test_f15_provenance_table_cells_are_escaped(ext_copy: Path) -> None:
    import re

    prov_path = ext_copy / "PROVENANCE.json"
    prov = json.loads(prov_path.read_text(encoding="utf-8"))
    prov["fixtures"][0]["upstream_path"] = "first|second"
    _write_json(prov_path, prov)
    fid = prov["fixtures"][0]["id"]
    gt = ext_copy / "fixtures" / "ground_truth.json"
    data = json.loads(gt.read_text(encoding="utf-8"))
    next(t for t in data["fixtures"] if t["id"] == fid)["label_source"] = "Example [label](sample.md) <b>x</b>"
    _write_json(gt, data)
    text = ext.render_external_readme(ext_copy)
    [row] = [line for line in text.split("\n") if line.startswith(f"| `{fid}` |")]
    assert len(re.findall(r"(?<!\\)\|", row)) == 6, row
    assert "`first\\|second`" in row
    assert "[label](sample.md)" not in text and "\\[label\\](sample.md)" in row
    assert "<b>" not in row and "\\<b\\>x\\</b\\>" in row
    assert ext._code("a|b\nc") == "`a\\|b c`"
    assert ext._md_cell("x\ny|z") == "x y\\|z"


def test_f16_label_provenance_wording_is_accurate() -> None:
    readme = (EXTERNAL_DIR / "README.md").read_text(encoding="utf-8")
    bench_readme = (ROOT / "benchmarks" / "email_bench" / "README.md").read_text(encoding="utf-8")
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "fixture content" in readme and "own test assertions" not in readme
    assert "labels taken from those projects' own tests" not in bench_readme
    assert "manifests and fixture content" in bench_readme
    assert "labels taken from the upstream projects' own tests" not in changelog


# --- g2 delta review regressions (F3, F4, F6, F7, F9, F11, G1-G5) -----------


def test_g2_f3_mixed_outer_pipe_header_table_is_stripped() -> None:
    truth = _truths()["talon_gmail"]
    mixed = "| Field | Value |\n--- | ---\nFrom | Alex\n"
    row = ext.score_wrapped_html(mixed, truth, thread_mode="latest")
    assert row["reply_recall"] == 0.0
    assert row["quote_isolation"] == 0.0


def test_g2_f4_no_fallback_when_all_reply_lines_shared_with_quote() -> None:
    truth = dict(_truths()["talon_gmail"])
    truth["upstream_reply_texts"] = ["Thanks,"]
    row = ext.score_wrapped_html("> Thanks,\n", truth, thread_mode="latest")
    assert row["quote_isolation"] == 0.0
    assert ext.GATE_NO_REPLY in row["misses"]["gates"]


def test_g2_f6_apostrophe_prefixed_mailbox_is_rejected() -> None:
    truth = _truths()["stalwart_fold_after_parameter_equals"]
    row = ext.score_native_eml("o'a@example.com logo.png", truth)
    assert row["header_recall"] == 0.0


def test_g2_f7_early_metadata_and_report_symlinks_rejected_before_read(ext_copy: Path, tmp_path: Path) -> None:
    secret = tmp_path / "outside.json"
    secret.write_text('{"schema": "email-bench-external-provenance/1"}', encoding="utf-8")
    prov = ext_copy / "PROVENANCE.json"
    prov.unlink()
    prov.symlink_to(secret)
    problems = ext.check_external(ext_copy)
    assert problems == ["PROVENANCE.json: resolves outside external directory"]


def test_g2_f9_report_integer_does_not_match_saved_boolean(ext_copy: Path) -> None:
    rp = ext_copy / "results" / "stdlib-email.json"
    op = ext_copy / "results" / "outputs" / "stdlib-email.json"
    report = json.loads(rp.read_text(encoding="utf-8"))
    report["supports_native_mbox"] = 1
    _write_json(rp, report)
    with pytest.raises(ValueError, match="supports_native_mbox"):
        ext.rescore_external_report(rp, op, ext_copy)


def test_g2_f11_provenance_json_member_name_scanned(ext_copy: Path) -> None:
    prov_path = ext_copy / "PROVENANCE.json"
    prov = json.loads(prov_path.read_text(encoding="utf-8"))
    prov["riak-users"] = "ok"
    _write_json(prov_path, prov)
    problems = ext.check_external(ext_copy)
    assert any("(key) contains disallowed string 'riak-users'" in p for p in problems), problems


def test_g2_g1_inline_code_gt_cannot_manufacture_blockquote() -> None:
    truth = _truths()["quotequail_apple_reply"]
    out = "Foo\n\n`> Some important email`\n"
    row = ext.score_wrapped_html(out, truth, thread_mode="full")
    assert row["turn_separation"] == 0.0


def test_g2_g2_whole_label_anchor_location_ignores_substring_blockquote() -> None:
    truth = _truths()["quotequail_apple_reply"]
    out = "> Some important emails\n\nFoo Some important email\n"
    row = ext.score_wrapped_html(out, truth, thread_mode="full")
    assert row["turn_separation"] == 0.0


def test_g2_g3_rescore_rejects_drifted_fixture_bytes(ext_copy: Path) -> None:
    rp = ext_copy / "results" / "stdlib-email.json"
    op = ext_copy / "results" / "outputs" / "stdlib-email.json"
    fx = ext_copy / "fixtures" / "talon_gmail.eml"
    fx.write_bytes(fx.read_bytes() + b"\n<!-- drift -->\n")
    with pytest.raises(ValueError, match="SHA-256"):
        ext.rescore_external_report(rp, op, ext_copy)


def test_g2_g4_splitter_ids_reject_duplicates_and_unrelated_ids(ext_copy: Path) -> None:
    rp = ext_copy / "results" / "stdlib-email.json"
    op = ext_copy / "results" / "outputs" / "stdlib-email.json"
    saved = json.loads(op.read_text(encoding="utf-8"))
    saved["splitter_ids"] = {"mailatlas_demo": ["eml::talon_gmail", "eml::talon_gmail"]}
    new_bytes = ext.serialize_outputs(saved)
    op.write_bytes(new_bytes)
    report = json.loads(rp.read_text(encoding="utf-8"))
    report["outputs_sha256"] = ext._sha256(new_bytes)
    _write_json(rp, report)
    with pytest.raises(ValueError, match="unique ordered mbox_split"):
        ext.rescore_external_report(rp, op, ext_copy)


def test_g2_g5_null_source_license_files_reports_problem_cleanly(ext_copy: Path) -> None:
    prov_path = ext_copy / "PROVENANCE.json"
    prov = json.loads(prov_path.read_text(encoding="utf-8"))
    prov["sources"]["talon"]["license_files"] = None
    _write_json(prov_path, prov)
    problems = ext.check_external(ext_copy)
    assert any("source talon: license_files must be a non-empty list of strings" in p for p in problems), problems


def test_combined_mbox_prefers_numbered_message_headings_over_forwarded_subject() -> None:
    combined = (
        "## Message 1\n\nSubject: First\n\nFreight conditions across the Midwest tightened again this week.\n\n"
        "## Message 2\n\nSubject: Fwd: Second\n\n"
        "Team, the timing note below matters for our weekly brief. "
        "Pull the procurement angle and the permitting risk into tomorrow's draft.\n\n"
        "---------- Forwarded message ---------\n"
        "From: Field Signals <alerts@fieldsignals.example>\n"
        "Subject: Second\n\nInner body.\n"
    )
    assert scorer._estimate_combined_message_count(combined) == 2
    truth = _truths()["mailatlas_demo"]
    scored = scorer.score_mbox_fixture(combined, ext._mbox_truth(truth), mode="native")
    assert scored["actual_message_count"] == 2
    assert scored["mbox_score"] == 1.0


def test_render_external_readme_limits_reflect_committed_comparators(ext_copy: Path) -> None:
    all_readme = ext.render_external_readme(ext_copy)
    assert "[`../constraints/`](../constraints/)" in all_readme
    assert "Comparator engines are not run on this track yet" not in all_readme

    (ext_copy / "results" / "xberg.json").unlink()
    partial_readme = ext.render_external_readme(ext_copy)
    assert "missing: `xberg`." in partial_readme

    for name, spec in adapters.ADAPTERS.items():
        if spec.requires:
            p = ext_copy / "results" / f"{name}.json"
            if p.exists():
                p.unlink()
    builtins_readme = ext.render_external_readme(ext_copy)
    assert "Comparator engines are not run on this track yet; only the built-in engines are committed." in builtins_readme
