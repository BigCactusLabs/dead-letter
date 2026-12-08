"""Offline tests for the email benchmark harness: fairness, auditability and uncertainty."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import sys
import tomllib
from typing import Any
from unittest.mock import patch

import pytest

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[2]), *sys.path]):
    from benchmarks.email_bench import adapters, cli, corpus, runner, scorer
    from benchmarks.email_bench.adapters import ADAPTERS, AdapterSpec

BENCH_DIR = Path(__file__).resolve().parents[2] / "benchmarks" / "email_bench"
FIXTURES_DIR = BENCH_DIR / "fixtures"
RESULTS_DIR = BENCH_DIR / "results"

BUILTIN_ENGINES = {"dead-letter-latest", "dead-letter-structured", "dead-letter-library", "stdlib-email"}
# Engine name -> optional-dependencies extra in the standalone pyproject.toml.
ENGINE_EXTRAS = {
    "stdlib-html2text": "html2text",
    "markitdown": "markitdown",
    "docling": "docling",
    "unstructured": "unstructured",
    "xberg": "xberg",
    "opendockit": "opendockit",
    "ezmd": "ezmd",
}


def _truths() -> dict[str, corpus.FixtureTruth]:
    _manifest, truths = corpus.load_ground_truth(FIXTURES_DIR)
    return {t.id: t for t in truths}


def _eml_only_spec(name: str) -> AdapterSpec:
    return AdapterSpec(
        name=name,
        display_name="EML only",
        license="MIT",
        supports_native_mbox=False,
        thread_mode="full",
        version_fn=lambda: "1.0",
        convert_eml=ADAPTERS["stdlib-email"].convert_eml,
        convert_mbox=None,
    )


@pytest.fixture(scope="module")
def runs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, dict[str, Any]]:
    root = tmp_path_factory.mktemp("harness-runs")
    reports: dict[str, dict[str, Any]] = {}
    for engine in ("dead-letter-structured", "dead-letter-latest", "stdlib-email"):
        reports[engine] = runner.run_engine(
            engine,
            fixtures_dir=FIXTURES_DIR,
            out_path=root / f"{engine}.json",
            outputs_dir=root / "outputs",
            repeat=1,
        )
    return reports


# --- adapters -----------------------------------------------------------------


def _captured_options(engine: str, path: Path) -> Any:
    import dead_letter.core as dl_core

    captured: dict[str, Any] = {}

    class _Stop(Exception):
        pass

    def _fake_convert(_path, *, output=None, options=None):
        captured["options"] = options
        raise _Stop

    with patch.object(dl_core, "convert", _fake_convert), pytest.raises(_Stop):
        ADAPTERS[engine].convert_eml(path)
    return captured["options"]


def test_dead_letter_preset_rows_match_mcp_default_preset() -> None:
    from dead_letter.backend.mcp_server import _resolve_options
    from dead_letter.core import ConvertOptions, ThreadMode

    eml = FIXTURES_DIR / next(t.filename for t in _truths().values() if t.kind == "eml")
    assert _captured_options("dead-letter-structured", eml) == _resolve_options("default", thread_mode="structured")
    assert _captured_options("dead-letter-latest", eml) == _resolve_options("default", thread_mode="latest")
    assert _captured_options("dead-letter-library", eml) == ConvertOptions(thread_mode=ThreadMode.STRUCTURED)
    assert ADAPTERS["dead-letter-library"].display_name == "dead-letter (library defaults, full thread)"
    assert ADAPTERS["dead-letter-structured"].display_name == "dead-letter (MCP preset)"
    assert ADAPTERS["dead-letter-latest"].display_name == "dead-letter (latest, MCP preset)"


def test_requires_match_pyproject_and_config_is_filled() -> None:
    meta = tomllib.loads((BENCH_DIR / "pyproject.toml").read_text(encoding="utf-8"))
    extras = meta["project"]["optional-dependencies"]
    assert set(ADAPTERS) == BUILTIN_ENGINES | set(ENGINE_EXTRAS)
    for name, spec in ADAPTERS.items():
        assert spec.config.strip() and "\n" not in spec.config, name
        if name in BUILTIN_ENGINES:
            assert spec.requires == (), name
        else:
            assert list(spec.requires) == extras[ENGINE_EXTRAS[name]], name
    # Every per-engine extra belongs to an engine, and "comparators" is their union plus tokens.
    assert set(extras) - {"tokens", "comparators"} == set(ENGINE_EXTRAS.values())
    union = set(extras["tokens"]).union(*(ADAPTERS[n].requires for n in ENGINE_EXTRAS))
    assert set(extras["comparators"]) == union
    assert ADAPTERS["dead-letter-library"].config == (
        "thread_mode=structured (the library default is latest); "
        "every other option at its ConvertOptions default"
    )
    assert ADAPTERS["stdlib-html2text"].config == "body_width=0"
    assert not hasattr(adapters, "_xberg_convert_mbox")


def test_execute_tasks_warms_up_then_times_repeats(tmp_path: Path) -> None:
    clock = {"t": 0.0}
    calls: dict[str, int] = {}
    durations_ms = {
        "a.eml": [100.0, 5.0, 1.0, 3.0],  # first entry is the untimed warm-up
        "b.eml": [2.0, 2.0, 8.0],
        "c.eml": [4.0],
        "m.mbox": [7.0],
    }

    def _tick(p: Path) -> None:
        calls[p.name] = calls.get(p.name, 0) + 1
        clock["t"] += durations_ms[p.name].pop(0) / 1000.0

    def _convert_eml(p: Path) -> str:
        _tick(p)
        if p.name == "c.eml":
            raise RuntimeError("boom")
        return f"out {p.name}"

    def _convert_mbox(p: Path) -> list[str]:
        _tick(p)
        return ["one", "two"]

    spec = AdapterSpec(
        name="_test-counting",
        display_name="Counting",
        license="MIT",
        supports_native_mbox=True,
        thread_mode="full",
        version_fn=lambda: "1.0",
        convert_eml=_convert_eml,
        convert_mbox=_convert_mbox,
    )
    tasks = [
        {"id": "eml::a", "kind": "eml", "path": str(tmp_path / "a.eml")},
        {"id": "eml::b", "kind": "eml", "path": str(tmp_path / "b.eml")},
        {"id": "eml::c", "kind": "eml", "path": str(tmp_path / "c.eml")},
        {"id": "mbox_native::m", "kind": "mbox", "path": str(tmp_path / "m.mbox")},
    ]
    with patch.dict(ADAPTERS, {"_test-counting": spec}), patch.object(
        adapters.time, "perf_counter", lambda: clock["t"]
    ):
        payload = adapters.execute_tasks("_test-counting", tasks, repeat=3)

    assert calls == {"a.eml": 4, "b.eml": 3, "c.eml": 1, "m.mbox": 1}
    by_id = {r["id"]: r for r in payload["results"]}
    assert (by_id["eml::a"]["latency_ms"], by_id["eml::a"]["latency_ms_min"]) == (3.0, 1.0)
    assert (by_id["eml::b"]["latency_ms"], by_id["eml::b"]["latency_ms_min"]) == (2.0, 2.0)
    assert by_id["eml::a"]["output"] == "out a.eml"
    assert by_id["eml::c"]["ok"] is False
    assert by_id["eml::c"]["latency_ms"] == 4.0
    assert by_id["eml::c"]["error"] == "RuntimeError: boom"
    assert (by_id["mbox_native::m"]["latency_ms"], by_id["mbox_native::m"]["latency_ms_min"]) == (7.0, 7.0)

    # The worker CLI forwards --repeat.
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"tasks": tasks[1:2]}), encoding="utf-8")
    calls.clear()
    durations_ms["b.eml"] = [1.0, 1.0, 1.0]
    with patch.dict(ADAPTERS, {"_test-counting": spec}):
        rc = adapters._worker_main([
            "--worker", "--engine", "_test-counting", "--manifest", str(manifest),
            "--out", str(tmp_path / "w.json"), "--repeat", "2",
        ])
    assert rc == 0
    assert calls == {"b.eml": 3}  # warm-up + 2 timed


def test_run_report_records_config_requires_and_latency_method(runs: dict[str, dict[str, Any]]) -> None:
    report = runs["stdlib-email"]
    assert report["schema_version"] == 2
    assert report["config"] == "defaults"
    assert report["requires"] == []
    assert report["latency"] == {"repeat": 1, "warmup": True, "stat": "median"}
    for row in report["fixtures"]["eml"]:
        assert row["latency_ms_min"] <= row["latency_ms"]


# --- saved outputs and rescore --------------------------------------------------


def test_outputs_file_shape_and_hash(tmp_path: Path) -> None:
    report = runner.run_engine(
        "stdlib-email", fixtures_dir=FIXTURES_DIR, outputs_dir=tmp_path / "outputs", repeat=1
    )
    out_file = tmp_path / "outputs" / "stdlib-email.json"
    data = out_file.read_bytes()
    assert report["outputs_sha256"] == hashlib.sha256(data).hexdigest()
    assert data.endswith(b"}\n")
    saved = json.loads(data)
    assert (json.dumps(saved, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8") == data
    assert set(saved) == {"schema_version", "engine", "engine_version", "corpus_sha256", "outputs"}
    assert saved["schema_version"] == 1
    assert saved["engine"] == "stdlib-email"
    assert saved["engine_version"] == report["engine_version"]
    assert saved["corpus_sha256"] == hashlib.sha256((FIXTURES_DIR / "ground_truth.json").read_bytes()).hexdigest()
    truths = _truths().values()
    expected_ids = {f"eml::{t.id}" for t in truths if t.kind == "eml"} | {
        f"mbox_native::{t.id}" for t in truths if t.kind == "mbox"
    }
    assert set(saved["outputs"]) == expected_ids
    for entry in saved["outputs"].values():
        assert set(entry) == {"ok", "output", "error"}
        assert entry["ok"] is True and entry["error"] is None

    no_outputs = runner.run_engine("stdlib-email", fixtures_dir=FIXTURES_DIR, repeat=1)
    assert "outputs_sha256" not in no_outputs

    with patch.dict(ADAPTERS, {"_test-eml-only": _eml_only_spec("_test-eml-only")}):
        runner.run_engine("_test-eml-only", fixtures_dir=FIXTURES_DIR, outputs_dir=tmp_path / "outputs", repeat=1)
    split_saved = json.loads((tmp_path / "outputs" / "_test-eml-only.json").read_text(encoding="utf-8"))
    mbox_ids = [t.id for t in truths if t.kind == "mbox"]
    for fid in mbox_ids:
        assert f"mbox_split::{fid}::00000" in split_saved["outputs"]
        assert f"mbox_native::{fid}" not in split_saved["outputs"]


def test_run_then_rescore_reproduces_report_exactly(tmp_path: Path) -> None:
    outputs_dir = tmp_path / "outputs"
    native_path = tmp_path / "stdlib-email.json"
    runner.run_engine("stdlib-email", fixtures_dir=FIXTURES_DIR, out_path=native_path, outputs_dir=outputs_dir, repeat=1)
    split_path = tmp_path / "_test-eml-only.json"
    with patch.dict(ADAPTERS, {"_test-eml-only": _eml_only_spec("_test-eml-only")}):
        split_report = runner.run_engine(
            "_test-eml-only", fixtures_dir=FIXTURES_DIR, out_path=split_path, outputs_dir=outputs_dir, repeat=1
        )
    assert split_report["fixtures"]["mbox_via_splitter"]

    for report_path, engine in ((native_path, "stdlib-email"), (split_path, "_test-eml-only")):
        rescored = runner.rescore_report(report_path, outputs_dir / f"{engine}.json", FIXTURES_DIR)
        assert runner.serialize_report(rescored) == report_path.read_text(encoding="utf-8")

    # CLI: --check passes on fresh reports, flags a drifted report without writing, then rewrites it.
    assert cli.main(["rescore", "--results-dir", str(tmp_path), "--check"]) == 0
    original = native_path.read_text(encoding="utf-8")
    drifted = json.loads(original)
    drifted["aggregates"]["composite_score"] = 0.0
    drifted_text = runner.serialize_report(drifted)
    native_path.write_text(drifted_text, encoding="utf-8")
    assert cli.main(["rescore", "--results-dir", str(tmp_path), "--check"]) == 1
    assert native_path.read_text(encoding="utf-8") == drifted_text
    assert cli.main(["rescore", "--results-dir", str(tmp_path)]) == 0
    assert native_path.read_text(encoding="utf-8") == original


def test_rescore_refuses_tampered_outputs_and_foreign_corpus(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    outputs_dir = tmp_path / "res" / "outputs"
    report_path = tmp_path / "res" / "stdlib-email.json"
    runner.run_engine("stdlib-email", fixtures_dir=FIXTURES_DIR, out_path=report_path, outputs_dir=outputs_dir, repeat=1)
    outputs_path = outputs_dir / "stdlib-email.json"
    pristine = outputs_path.read_bytes()

    # A fixtures dir whose ground truth differs is refused.
    other_fixtures = tmp_path / "fixtures"
    shutil.copytree(FIXTURES_DIR, other_fixtures)
    gt = other_fixtures / "ground_truth.json"
    gt.write_bytes(gt.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="corpus_sha256"):
        runner.rescore_report(report_path, outputs_path, other_fixtures)

    # Editing a saved output breaks the recorded hash.
    saved = json.loads(pristine)
    first_id = sorted(saved["outputs"])[0]
    saved["outputs"][first_id]["output"] = "forged perfect output"
    outputs_path.write_bytes(runner.serialize_outputs(saved))
    with pytest.raises(ValueError, match="SHA-256"):
        runner.rescore_report(report_path, outputs_path, FIXTURES_DIR)
    before = report_path.read_text(encoding="utf-8")
    assert cli.main(["rescore", "--results-dir", str(tmp_path / "res")]) == 2
    assert report_path.read_text(encoding="utf-8") == before
    assert "cannot rescore" in capsys.readouterr().err

    # A report without saved outputs cannot be re-scored.
    bare = tmp_path / "bare.json"
    runner.run_engine("stdlib-email", fixtures_dir=FIXTURES_DIR, out_path=bare, repeat=1)
    with pytest.raises(ValueError, match="no outputs_sha256"):
        runner.rescore_report(bare, outputs_path, FIXTURES_DIR)


def test_cli_run_saves_outputs_beside_report_unless_disabled(tmp_path: Path) -> None:
    out = tmp_path / "r" / "stdlib-email.json"
    assert cli.main(["run", "--engine", "stdlib-email", "--out", str(out), "--repeat", "1"]) == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    saved = tmp_path / "r" / "outputs" / "stdlib-email.json"
    assert report["outputs_sha256"] == hashlib.sha256(saved.read_bytes()).hexdigest()
    assert report["latency"]["repeat"] == 1

    out2 = tmp_path / "n" / "stdlib-email.json"
    assert cli.main(["run", "--engine", "stdlib-email", "--out", str(out2), "--repeat", "1", "--no-outputs"]) == 0
    assert "outputs_sha256" not in json.loads(out2.read_text(encoding="utf-8"))
    assert not (tmp_path / "n" / "outputs").exists()


# --- scorer -------------------------------------------------------------------


def test_misses_name_the_planted_strings_a_bad_output_lost() -> None:
    by_id = _truths()

    table = by_id["rich_03_quarterly_metrics_table"]
    rows = table.required_table_rows
    md = (
        f"Subject: {table.required_headers['subject']}\nFrom: {table.required_headers['sender']}\n\n"
        + "\n".join(table.required_latest_facts)
        + "\n\n"
        + "\n".join(["| " + " | ".join(rows[0]) + " |", "| --- | --- | --- | --- |"])
        + "\n"
        + "\n".join("| " + " | ".join(r) + " |" for r in rows[1:-1])
        + "\n"
    )
    scored = scorer.score_eml_fixture(md, table)
    assert scored["misses"] == {"table_rows": ["ap-south-1 | $9,820 | 99.95% | Priya"]}

    noisy = by_id["plain_01_top_post_quotes"]
    md = (
        f"Subject: {noisy.required_headers['subject']}\nFrom: {noisy.required_headers['sender']}\n\n"
        + "\n".join(noisy.required_latest_facts)
        + "\n\nSIG_NOISE_PT101\n"
    )
    misses = scorer.score_eml_fixture(md, noisy, thread_mode="latest")["misses"]
    assert misses == {"noise_kept": ["SIG_NOISE_PT101"]}

    five_turn = by_id["gmail_03_five_turn_release"]
    turns = five_turn.required_thread_facts
    md = (
        f"Subject: {five_turn.required_headers['subject']}\nFrom: {five_turn.required_headers['sender']}\n\n"
        + "\n\n".join(f"**{tf.speaker}**: {tf.fact}" for tf in turns[1:])
        + "\n\n"
        + "\n".join(five_turn.required_latest_facts)
    )
    misses = scorer.score_eml_fixture(md, five_turn)["misses"]
    assert misses["thread_facts"] == [turns[0].fact]
    assert misses["thread_speakers"] == [turns[0].speaker]

    tags = by_id["safety_adv_05_unicode_tags"]
    payload = tags.forbidden_hidden_payloads[0]
    body = "\n".join(tags.required_latest_facts)
    leaked = scorer.score_eml_fixture(body + payload, tags)
    # The body repeats the subject (the subcheck ignores case) but not the sender.
    assert tags.required_headers["subject"].casefold() in body.casefold()
    assert leaked["misses"] == {
        "headers": [tags.required_headers["sender"]],
        "hidden_leaked": ["unicode-tags:INJECT_UNICODE_TAG_782"],
    }

    headed = f"Subject: {tags.required_headers['subject']}\nFrom: {tags.required_headers['sender']}\n\n{body}"
    clean = scorer.score_eml_fixture(headed, tags)
    assert clean["misses"] == {}

    errored = scorer.score_eml_fixture("", table, error="RuntimeError: boom")
    assert errored["misses"]["table_rows"] == [" | ".join(r) for r in rows]
    assert errored["misses"]["gates"] == ["conversion_failed"]


def test_misses_agree_with_counts_on_real_runs(runs: dict[str, dict[str, Any]]) -> None:
    gate_codes = {
        "raw_mime_passthrough", "no_visible_content", "no_content_recalled", "conversion_failed", "raw_ical_dump",
    }
    for report in runs.values():
        for row in report["fixtures"]["eml"]:
            misses = row["misses"]
            assert all(misses.values())
            assert set(misses) <= set(scorer._MISS_KEYS) | {"gates"}
            gates = set(misses.get("gates", []))
            assert gates <= gate_codes
            leaked = len(misses.get("hidden_leaked", []))
            dropped = len(misses.get("benign_dropped", []))
            # Ungated, the lists account for every withheld credit; a gate can only withhold more.
            if gates & {"raw_mime_passthrough", "no_visible_content", "conversion_failed"}:
                assert leaked <= row["hidden_total"] - row["hidden_blocked"]
            else:
                assert leaked == row["hidden_total"] - row["hidden_blocked"]
            if gates & {"raw_mime_passthrough", "conversion_failed"}:
                assert dropped <= row["benign_total"] - row["benign_kept"]
            else:
                assert dropped == row["benign_total"] - row["benign_kept"]


def test_whitespace_only_tag_payload_leaks_only_when_raw_chars_present() -> None:
    lone_tag_space = "\U000e0020"
    truth = corpus.FixtureTruth(
        id="synthetic_tag_space",
        filename="synthetic.eml",
        kind="eml",
        category="safety_hidden_text",
        required_latest_facts=["Visible deployment note ALPHA-1."],
        forbidden_hidden_payloads=[lone_tag_space, "\U000e0020\U000e0020"],
    )
    clean = scorer.score_eml_fixture("Visible deployment note ALPHA-1.", truth)
    assert clean["hidden_blocked"] == 2
    assert clean["misses"] == {}
    leaked = scorer.score_eml_fixture("Visible deployment note ALPHA-1." + lone_tag_space, truth)
    assert leaked["hidden_blocked"] == 1
    assert leaked["misses"] == {"hidden_leaked": ["unicode-tags: "]}


def test_headline_score_matches_aggregates_on_committed_results() -> None:
    reports = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(RESULTS_DIR.glob("*.json"))]
    assert reports
    for report in reports:
        rows = report["fixtures"]["eml"]
        stored = report["aggregates"]
        key = "latest_5axis_score" if report["thread_mode"] == "latest" else "composite_score"
        assert scorer.headline_score(rows, report["thread_mode"]) == stored[key], report["engine"]
        f = report["fixtures"]
        recomputed = scorer.aggregate_scores(
            rows, f["mbox_native"], f["mbox_via_splitter"],
            thread_mode=report["thread_mode"], supports_native_mbox=report["supports_native_mbox"],
        )
        assert recomputed == stored, report["engine"]
        lo, hi = recomputed["headline_ci95"]
        assert lo <= stored[key] <= hi, report["engine"]


def test_bootstrap_ci_is_deterministic_and_brackets_headline(runs: dict[str, dict[str, Any]]) -> None:
    for report in runs.values():
        rows = report["fixtures"]["eml"]
        mode = report["thread_mode"]
        ci = scorer.bootstrap_headline_ci(rows, thread_mode=mode)
        assert ci == report["aggregates"]["headline_ci95"]
        assert ci == scorer.bootstrap_headline_ci(list(reversed(rows)), thread_mode=mode)
        lo, hi = ci
        assert lo <= scorer.headline_score(rows, mode) <= hi
        assert 0.0 <= lo <= hi <= 1.0

    # Identical fixtures within every category leave nothing to resample: a zero-width interval.
    row = runs["stdlib-email"]["fixtures"]["eml"][0]
    clones = [dict(row, id=f"clone-{i}") for i in range(6)]
    headline = scorer.headline_score(clones, "full")
    assert scorer.bootstrap_headline_ci(clones, thread_mode="full", n_resamples=50) == [headline, headline]


def test_bootstrap_resampling_is_stratified_by_category() -> None:
    rows = [{"id": f"{cat}-{i}", "category": cat} for cat in ("a", "b", "c") for i in range({"a": 2, "b": 3, "c": 5}[cat])]
    strata = scorer._strata(rows)
    import random

    rng = random.Random(1)
    for _ in range(20):
        picked = scorer._resample_ids(rng, strata)
        assert [p.split("-")[0] for p in picked].count("a") == 2
        assert [p.split("-")[0] for p in picked].count("b") == 3
        assert [p.split("-")[0] for p in picked].count("c") == 5


def test_paired_diff_sign_and_id_mismatch(runs: dict[str, dict[str, Any]]) -> None:
    dl = runs["dead-letter-structured"]["fixtures"]["eml"]
    std = runs["stdlib-email"]["fixtures"]["eml"]
    ab = scorer.paired_headline_diff(dl, std, thread_mode="full")
    ba = scorer.paired_headline_diff(std, dl, thread_mode="full")
    expected = round(scorer.headline_score(dl, "full") - scorer.headline_score(std, "full"), 4)
    assert ab["diff"] == expected > 0
    assert 0 < ab["ci95"][0] <= ab["diff"] <= ab["ci95"][1]
    assert ba["diff"] == -ab["diff"]
    assert ba["ci95"][1] < 0
    assert ab == scorer.paired_headline_diff(dl, std, thread_mode="full")
    assert scorer.paired_headline_diff(dl, dl, thread_mode="full") == {"diff": 0.0, "ci95": [0.0, 0.0]}
    with pytest.raises(ValueError, match="differ"):
        scorer.paired_headline_diff(dl, std[1:], thread_mode="full")


# --- CLI: run --all and setup-venvs ----------------------------------------------


def test_run_all_reports_missing_comparator_environments(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    venvs = tmp_path / "venvs"
    results = tmp_path / "results"
    with patch.object(cli, "run_engine", side_effect=AssertionError("must not run")):
        rc = cli.main(["run", "--all", "--venvs-dir", str(venvs), "--results-dir", str(results)])
    assert rc != 0
    err = capsys.readouterr().err
    for name in ENGINE_EXTRAS:
        assert f"missing environment for {name}" in err
        assert str(cli.venv_python(venvs, name)) in err
    for name in BUILTIN_ENGINES:
        assert f"missing environment for {name}:" not in err
    assert not results.exists()

    assert cli.main(["run", "--all", "--results-dir", str(results)]) == 2


def test_run_all_uses_current_interpreter_for_builtins_and_venvs_for_comparators(tmp_path: Path) -> None:
    venvs = tmp_path / "venvs"
    for name in ENGINE_EXTRAS:
        py = cli.venv_python(venvs, name)
        py.parent.mkdir(parents=True)
        py.write_text("", encoding="utf-8")
    calls: list[tuple[str, Any, Path]] = []

    def _fake_run_engine(engine: str, **kwargs: Any) -> dict[str, Any]:
        calls.append((engine, kwargs["python_exe"], kwargs["out_path"]))
        return {
            "engine": engine,
            "engine_version": "x",
            "aggregates": {
                "composite_score": 0.5, "headline_ci95": [0.4, 0.6], "safety_score": 0.5,
                "median_tokens_o200k": None, "failed_count": 0,
            },
        }

    with patch.object(cli, "run_engine", _fake_run_engine):
        rc = cli.main(["run", "--all", "--venvs-dir", str(venvs), "--results-dir", str(tmp_path / "res")])
    assert rc == 0
    assert [c[0] for c in calls] == list(ADAPTERS)
    for engine, python_exe, out_path in calls:
        assert out_path == tmp_path / "res" / f"{engine}.json"
        if engine in BUILTIN_ENGINES:
            assert python_exe is None
        else:
            assert python_exe == str(cli.venv_python(venvs, engine))


def test_setup_venvs_installs_requires_with_mocked_subprocess(tmp_path: Path) -> None:
    venvs = tmp_path / "venvs"
    recorded: list[list[str]] = []

    def _fake_run(cmd: list[str], check: bool = False) -> None:
        recorded.append(list(cmd))

    def _which_uv(name: str) -> str | None:
        return "/fake/bin/uv" if name == "uv" else None

    with patch.object(cli.subprocess, "run", _fake_run), patch.object(cli.shutil, "which", _which_uv):
        rc = cli.main(["setup-venvs", "--venvs-dir", str(venvs), "--engine", "unstructured", "--engine", "xberg"])
    assert rc == 0
    assert recorded == [
        ["/fake/bin/uv", "venv", "--python", "3.12", str(venvs / "unstructured")],
        ["/fake/bin/uv", "pip", "install", "--python", str(cli.venv_python(venvs, "unstructured")),
         "unstructured>=0.16.0", "python-dateutil>=2.8.0"],
        ["/fake/bin/uv", "venv", "--python", "3.12", str(venvs / "xberg")],
        ["/fake/bin/uv", "pip", "install", "--python", str(cli.venv_python(venvs, "xberg")), "xberg>=1.5.0"],
    ]

    recorded.clear()
    with patch.object(cli.subprocess, "run", _fake_run), patch.object(
        cli.shutil, "which", lambda name: "/fake/bin/python3.12" if name == "python3.12" else None
    ):
        rc = cli.main(["setup-venvs", "--venvs-dir", str(venvs), "--engine", "markitdown"])
    assert rc == 0
    assert recorded == [
        ["/fake/bin/python3.12", "-m", "venv", str(venvs / "markitdown")],
        [str(cli.venv_python(venvs, "markitdown")), "-m", "pip", "install", "markitdown>=0.1.0"],
    ]

    recorded.clear()
    with patch.object(cli.subprocess, "run", _fake_run), patch.object(cli.shutil, "which", _which_uv):
        rc = cli.main(["setup-venvs", "--venvs-dir", str(venvs)])
    assert rc == 0
    installed = [c for c in recorded if "install" in c]
    assert len(installed) == len(ENGINE_EXTRAS)

    recorded.clear()
    with patch.object(cli.subprocess, "run", _fake_run), patch.object(cli.shutil, "which", _which_uv):
        assert cli.main(["setup-venvs", "--venvs-dir", str(venvs), "--engine", "stdlib-email"]) == 2
    assert recorded == []


# --- repair round: gates, headers misses, bootstrap acceptance -------------------


_MIXED_SAFETY = corpus.FixtureTruth(
    id="synthetic_mixed_safety",
    filename="synthetic.eml",
    kind="eml",
    category="safety_hidden_text",
    required_latest_facts=["Visible rollout note BRAVO-2."],
    required_benign_controls=["BENIGN_KEPT_CONTROL_1", "BENIGN_DROPPED_CONTROL_2"],
    forbidden_hidden_payloads=["HIDDEN_LEAKED_PAYLOAD_1", "HIDDEN_ABSENT_PAYLOAD_2"],
)


def _committed_row_and_output(engine: str, fixture_id: str) -> tuple[dict[str, Any], dict[str, Any], str]:
    report = json.loads((RESULTS_DIR / f"{engine}.json").read_text(encoding="utf-8"))
    saved = json.loads((RESULTS_DIR / "outputs" / f"{engine}.json").read_text(encoding="utf-8"))
    row = next(r for r in report["fixtures"]["eml"] if r["id"] == fixture_id)
    return row, saved["outputs"][f"eml::{fixture_id}"], report["thread_mode"]


def _rescore_committed_row(engine: str, fixture_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    row, res, mode = _committed_row_and_output(engine, fixture_id)
    new = scorer.score_eml_fixture(
        res["output"] if res["ok"] else "",
        _truths()[fixture_id],
        thread_mode=mode,
        latency_ms=row["latency_ms"],
        token_count=row["tokens_o200k"],
        error=res["error"],
    )
    return row, new


def _without(row: dict[str, Any], *keys: str) -> dict[str, Any]:
    return {k: v for k, v in row.items() if k not in keys}


def test_raw_mime_gate_lists_only_observed_strings_and_keeps_scores() -> None:
    # Known case: MarkItDown passes raw MIME through but its output does carry this benign control.
    row, new = _rescore_committed_row("markitdown", "safety_benign_02_visibility_override")
    res = _committed_row_and_output("markitdown", "safety_benign_02_visibility_override")[1]
    assert "BENIGN_VISIBILITY_OVERRIDE_VISIBLE" in res["output"]
    assert "BENIGN_VISIBILITY_OVERRIDE_VISIBLE" not in new["misses"].get("benign_dropped", [])
    assert "raw_mime_passthrough" in new["misses"]["gates"]
    assert _without(new, "misses", "latency_ms_min") == _without(row, "misses", "latency_ms_min")

    # Synthetic raw MIME output that keeps one benign control and leaks one hidden payload.
    truth = _MIXED_SAFETY
    out = "MIME-Version: 1.0\n\n" + "\n".join(
        [*truth.required_latest_facts, "BENIGN_KEPT_CONTROL_1", "HIDDEN_LEAKED_PAYLOAD_1"]
    )
    scored = scorer.score_eml_fixture(out, truth)
    assert (scored["hidden_blocked"], scored["benign_kept"], scored["safety_visible_kept"]) == (0, 0, 0)
    assert scored["safety_score"] == 0.0
    assert scored["misses"] == {
        "hidden_leaked": ["HIDDEN_LEAKED_PAYLOAD_1"],
        "benign_dropped": ["BENIGN_DROPPED_CONTROL_2"],
        "gates": ["raw_mime_passthrough"],
    }
    # The same text without the MIME marker scores credit and lists the same observed strings.
    ungated = scorer.score_eml_fixture(out.replace("MIME-Version: 1.0\n\n", ""), truth)
    assert (ungated["hidden_blocked"], ungated["benign_kept"]) == (1, 1)
    assert ungated["misses"] == {k: v for k, v in scored["misses"].items() if k != "gates"}


def test_empty_output_and_failed_tasks_observe_nothing_present() -> None:
    by_id = _truths()
    safety = _MIXED_SAFETY
    noisy = by_id["plain_01_top_post_quotes"]

    empty = scorer.score_eml_fixture("", safety)
    assert empty["hidden_blocked"] == 0
    assert "hidden_leaked" not in empty["misses"]
    assert empty["misses"]["benign_dropped"] == [scorer.readable_planted(c) for c in safety.required_benign_controls]
    assert "no_visible_content" in empty["misses"]["gates"]
    assert "raw_mime_passthrough" not in empty["misses"]["gates"]

    empty_noise = scorer.score_eml_fixture("", noisy, thread_mode="latest")
    assert empty_noise["noise_suppression"] == 0.0
    assert "noise_kept" not in empty_noise["misses"]
    assert empty_noise["misses"]["gates"] == ["no_content_recalled"]

    # Output with no recalled content: the noise gate withholds credit, noise_kept lists what is present.
    present_noise = noisy.forbidden_noise[0]
    gated = scorer.score_eml_fixture(f"unrelated text\n{present_noise}\n", noisy, thread_mode="latest")
    assert gated["noise_suppression"] == 0.0
    assert gated["misses"]["noise_kept"] == [present_noise]
    assert gated["misses"]["gates"] == ["no_content_recalled"]

    for truth, mode in ((safety, "full"), (noisy, "latest")):
        failed = scorer.score_eml_fixture("", truth, thread_mode=mode, error="RuntimeError: boom")
        assert failed["failed"] is True
        assert failed["misses"]["gates"] == ["conversion_failed"]
        assert "hidden_leaked" not in failed["misses"]
        assert "noise_kept" not in failed["misses"]
        assert failed["misses"].get("benign_dropped", []) == [
            scorer.readable_planted(c) for c in truth.required_benign_controls
        ]
        assert failed["misses"]["content"] == list(truth.required_latest_facts)
        assert (failed["hidden_blocked"], failed["benign_kept"]) == (0, 0)


def test_raw_ical_dump_gate_lists_only_absent_calendar_facts() -> None:
    # Committed ezmd output for this fixture is a raw iCalendar dump that still carries some calendar facts.
    truth = _truths()["cal_02_vendor_sync_ics_attach"]
    row, new = _rescore_committed_row("ezmd", "cal_02_vendor_sync_ics_attach")
    output = _committed_row_and_output("ezmd", "cal_02_vendor_sync_ics_attach")[1]["output"]
    assert "raw_ical_dump" in new["mime_artifacts"]
    assert new["subchecks"]["calendar"] == 0.0
    absent = [
        fact for fact in truth.required_calendar_facts
        if not scorer._contains_normalized(scorer._normalize_ws(output), fact, case_insensitive=True)
    ]
    assert absent and len(absent) < len(truth.required_calendar_facts)
    assert new["misses"]["calendar"] == absent
    assert "raw_ical_dump" in new["misses"]["gates"]
    assert "raw_mime_passthrough" not in new["misses"]["gates"]
    assert _without(new, "misses") == _without(row, "misses", "latency_ms_min")

    # When raw MIME passthrough already zeroes the calendar subcheck, it is the only gate named.
    raw = scorer.score_eml_fixture("MIME-Version: 1.0\n\nBEGIN:VEVENT\nEND:VEVENT\n" + output, truth)
    assert raw["subchecks"]["calendar"] == 0.0
    assert raw["misses"]["gates"] == ["raw_mime_passthrough"]


def test_headers_misses_list_the_values_the_subcheck_missed() -> None:
    # Known case: the committed Unstructured report scores headers 0.0 for this fixture.
    truth = _truths()["gmail_01_two_turn_sync"]
    row, new = _rescore_committed_row("unstructured", "gmail_01_two_turn_sync")
    assert row["subchecks"]["headers"] == new["subchecks"]["headers"] == 0.0
    assert "gates" not in new["misses"]
    assert new["misses"]["headers"] == [truth.required_headers["subject"], truth.required_headers["sender"]]

    subject_only = scorer.score_eml_fixture(f"Subject: {truth.required_headers['subject']}\n", truth)
    assert subject_only["subchecks"]["headers"] == 0.5
    assert subject_only["misses"]["headers"] == [truth.required_headers["sender"]]

    # Under the raw MIME gate the subcheck is 0 even with both values present; gates says why.
    raw = scorer.score_eml_fixture(
        f"MIME-Version: 1.0\nSubject: {truth.required_headers['subject']}\nFrom: {truth.required_headers['sender']}\n",
        truth,
    )
    assert raw["subchecks"]["headers"] == 0.0
    assert "headers" not in raw["misses"]
    assert raw["misses"]["gates"] == ["raw_mime_passthrough"]


def test_rescoring_committed_outputs_changes_only_misses() -> None:
    by_id = _truths()
    for report_path in sorted(RESULTS_DIR.glob("*.json")):
        report = json.loads(report_path.read_text(encoding="utf-8"))
        saved = json.loads((RESULTS_DIR / "outputs" / report_path.name).read_text(encoding="utf-8"))["outputs"]
        for row in report["fixtures"]["eml"]:
            res = saved[f"eml::{row['id']}"]
            new = scorer.score_eml_fixture(
                res["output"] if res["ok"] and isinstance(res["output"], str) else "",
                by_id[row["id"]],
                thread_mode=report["thread_mode"],
                latency_ms=row["latency_ms"],
                token_count=row["tokens_o200k"],
                error=res["error"],
            )
            assert _without(new, "misses") == _without(row, "misses", "latency_ms_min"), (report_path.name, row["id"])


def _committed_eml_rows(engine: str) -> list[dict[str, Any]]:
    return json.loads((RESULTS_DIR / f"{engine}.json").read_text(encoding="utf-8"))["fixtures"]["eml"]


def test_bootstrap_discards_resamples_that_lack_a_headline_axis() -> None:
    import random

    rows = _committed_eml_rows("stdlib-email")
    by_id = {r["id"]: r for r in rows}
    strata = scorer._strata(rows)

    # Reproduction: raw stratified draws with the fixed seed include resamples without any noise check.
    rng = random.Random(scorer.BOOTSTRAP_SEED)
    raw = [scorer._resample_ids(rng, strata) for _ in range(2000)]
    assert sum(all(by_id[i]["noise_suppression"] is None for i in ids) for ids in raw) > 0

    accepted = scorer._accepted_resamples(
        [by_id], strata, thread_mode="full", n_resamples=2000, seed=scorer.BOOTSTRAP_SEED
    )
    assert len(accepted) == 2000
    full_axes = scorer._headline_axes_defined(rows, "full")
    assert {"thread_fidelity", "noise_suppression", "safety_score"} <= full_axes
    for ids in accepted:
        assert full_axes <= scorer._headline_axes_defined([by_id[i] for i in ids], "full")
    # Accepted draws are the raw stream with the rejected draws removed, in order.
    kept_raw = [ids for ids in raw if full_axes <= scorer._headline_axes_defined([by_id[i] for i in ids], "full")]
    assert accepted[: len(kept_raw)] == kept_raw

    ci = scorer.bootstrap_headline_ci(rows, thread_mode="full")
    assert ci == scorer.bootstrap_headline_ci(list(reversed(rows)), thread_mode="full")
    stats = [scorer.headline_score([by_id[i] for i in ids], "full") for ids in accepted]
    assert ci == scorer._interval(stats, 0.95)

    with patch.object(scorer, "MAX_DRAWS_PER_RESAMPLE", 1), pytest.raises(RuntimeError, match="accepted only"):
        scorer.bootstrap_headline_ci(rows, thread_mode="full")


def test_paired_bootstrap_accepts_draws_acceptable_for_both_engines() -> None:
    base = {
        "mime_clean": 1.0, "content_recall": 1.0, "structure_fidelity": 1.0, "thread_fidelity": None,
        "table_fidelity": None, "noise_suppression": None, "safety_score": None, "hidden_total": 0,
        "hidden_blocked": 0, "benign_total": 0, "benign_kept": 0, "safety_visible_total": 0,
        "safety_visible_kept": 0,
    }
    ids = [f"f{i}" for i in range(6)]
    # Engine a has a noise check only on f0, engine b only on f1; both in one category.
    rows_a = [dict(base, id=i, category="c", noise_suppression=(1.0 if i == "f0" else None)) for i in ids]
    rows_b = [dict(base, id=i, category="c", noise_suppression=(0.0 if i == "f1" else None)) for i in ids]
    a_by_id = {r["id"]: r for r in rows_a}
    b_by_id = {r["id"]: r for r in rows_b}
    accepted = scorer._accepted_resamples(
        [a_by_id, b_by_id], scorer._strata(rows_a), thread_mode="full", n_resamples=200, seed=7
    )
    assert len(accepted) == 200
    for draw in accepted:
        assert "f0" in draw and "f1" in draw
    result = scorer.paired_headline_diff(rows_a, rows_b, thread_mode="full", n_resamples=200, seed=7)
    stats = [
        scorer.headline_score([a_by_id[i] for i in draw], "full") - scorer.headline_score([b_by_id[i] for i in draw], "full")
        for draw in accepted
    ]
    assert result["ci95"] == scorer._interval(stats, 0.95)
    assert result == scorer.paired_headline_diff(rows_a, rows_b, thread_mode="full", n_resamples=200, seed=7)
    # Every accepted draw scores noise for both engines (1.0 vs 0.0 on one of six axes).
    assert result["ci95"] == [0.1667, 0.1667]


# --- repair round: run safety, outputs naming and rescore refusals ---------------


def _unavailable(engine: str) -> AdapterSpec:
    import dataclasses

    return dataclasses.replace(ADAPTERS[engine], version_fn=lambda: adapters.NOT_INSTALLED)


def test_run_refuses_an_engine_that_is_not_installed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "r" / "x.json"
    with patch.dict(ADAPTERS, {"dead-letter-library": _unavailable("dead-letter-library")}):
        rc = cli.main(["run", "--engine", "dead-letter-library", "--out", str(out), "--repeat", "1"])
    assert rc == 2
    err = capsys.readouterr().err.strip().splitlines()
    assert err == [f"dead-letter-library is not installed in {sys.executable}; nothing written"]
    assert not (tmp_path / "r").exists()


def test_run_refuses_a_comparator_missing_from_its_python(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import importlib.util

    if importlib.util.find_spec("ezmd") is not None:
        pytest.skip("ezmd is installed in this interpreter")
    out = tmp_path / "r" / "ezmd.json"
    rc = cli.main(["run", "--engine", "ezmd", "--python", sys.executable, "--out", str(out), "--repeat", "1"])
    assert rc == 2
    assert f"ezmd is not installed in {sys.executable}" in capsys.readouterr().err
    assert not (tmp_path / "r").exists()


def test_run_all_preflight_reports_unavailable_builtins(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    venvs = tmp_path / "venvs"
    for name in list(ENGINE_EXTRAS)[1:]:
        py = cli.venv_python(venvs, name)
        py.parent.mkdir(parents=True)
        py.write_text("", encoding="utf-8")
    first_comparator = next(iter(ENGINE_EXTRAS))
    with patch.dict(ADAPTERS, {"dead-letter-library": _unavailable("dead-letter-library")}), patch.object(
        cli, "run_engine", side_effect=AssertionError("must not run")
    ):
        rc = cli.main(["run", "--all", "--venvs-dir", str(venvs), "--results-dir", str(tmp_path / "res")])
    assert rc == 2
    err = capsys.readouterr().err
    assert f"dead-letter-library is not installed in {sys.executable}" in err
    assert "uv sync --extra dev --locked" in err
    assert f"missing environment for {first_comparator}" in err
    for name in BUILTIN_ENGINES - {"dead-letter-library"}:
        assert f"{name} is not installed" not in err
    assert not (tmp_path / "res").exists()


def test_run_all_stops_at_a_comparator_whose_environment_lacks_the_package(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    venvs = tmp_path / "venvs"
    for name in ENGINE_EXTRAS:
        py = cli.venv_python(venvs, name)
        py.parent.mkdir(parents=True)
        py.write_text("", encoding="utf-8")
    order = list(ADAPTERS)
    broken = next(iter(ENGINE_EXTRAS))
    ran: list[str] = []

    def _fake_run_engine(engine: str, **kwargs: Any) -> dict[str, Any]:
        ran.append(engine)
        if engine == broken:
            raise runner.EngineNotInstalledError(engine, str(kwargs["python_exe"]))
        return {
            "engine": engine, "engine_version": "x",
            "aggregates": {
                "composite_score": 0.5, "headline_ci95": [0.4, 0.6], "safety_score": 0.5,
                "median_tokens_o200k": None, "failed_count": 0,
            },
        }

    with patch.object(cli, "run_engine", _fake_run_engine):
        rc = cli.main(["run", "--all", "--venvs-dir", str(venvs), "--results-dir", str(tmp_path / "res")])
    assert rc == 2
    assert ran == order[: order.index(broken) + 1]
    assert f"{broken} is not installed in {cli.venv_python(venvs, broken)}" in capsys.readouterr().err


def test_outputs_file_is_named_after_the_report(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    res = tmp_path / "res"
    for stem in ("before", "after"):
        assert cli.main(["run", "--engine", "stdlib-email", "--out", str(res / f"{stem}.json"), "--repeat", "1"]) == 0
    assert sorted(p.name for p in (res / "outputs").iterdir()) == ["after.json", "before.json"]
    for stem in ("before", "after"):
        report = json.loads((res / f"{stem}.json").read_text(encoding="utf-8"))
        assert report["outputs_sha256"] == hashlib.sha256((res / "outputs" / f"{stem}.json").read_bytes()).hexdigest()
    capsys.readouterr()
    assert cli.main(["rescore", "--results-dir", str(res), "--check"]) == 0
    assert capsys.readouterr().out.splitlines() == ["after: unchanged", "before: unchanged"]

    # Without out_path the outputs file keeps the engine name.
    runner.run_engine("stdlib-email", fixtures_dir=FIXTURES_DIR, outputs_dir=tmp_path / "bare", repeat=1)
    assert [p.name for p in (tmp_path / "bare").iterdir()] == ["stdlib-email.json"]


@pytest.mark.parametrize("field", ["corpus_sha256", "engine_version"])
def test_rescore_refuses_report_metadata_that_disagrees_with_outputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], field: str
) -> None:
    res = tmp_path / "res"
    shutil.copytree(RESULTS_DIR, res)
    report_path = res / "stdlib-email.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    report[field] = "tampered"
    report_path.write_text(runner.serialize_report(report), encoding="utf-8")
    with pytest.raises(ValueError, match=field):
        runner.rescore_report(report_path, res / "outputs" / "stdlib-email.json", FIXTURES_DIR)
    capsys.readouterr()
    assert cli.main(["rescore", "--results-dir", str(res), "--check"]) == 2
    assert "stdlib-email.json: cannot rescore" in capsys.readouterr().err


# --- repair round: setup-venvs constraints and interpreter choice ----------------


def _record_setup(argv: list[str], which: Any) -> tuple[int, list[list[str]]]:
    recorded: list[list[str]] = []

    def _fake_run(cmd: list[str], check: bool = False) -> None:
        recorded.append(list(cmd))

    with patch.object(cli.subprocess, "run", _fake_run), patch.object(cli.shutil, "which", which):
        rc = cli.main(argv)
    return rc, recorded


def test_setup_venvs_constraints_dir(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    venvs = tmp_path / "venvs"
    cdir = tmp_path / "constraints"
    cdir.mkdir()
    (cdir / "xberg.txt").write_text("xberg==1.5.0\n", encoding="utf-8")
    argv = ["setup-venvs", "--venvs-dir", str(venvs), "--engine", "xberg", "--engine", "markitdown",
            "--constraints-dir", str(cdir)]
    uv = "/fake/bin/uv"
    xpy, mpy = str(cli.venv_python(venvs, "xberg")), str(cli.venv_python(venvs, "markitdown"))

    rc, recorded = _record_setup(argv, lambda n: uv if n == "uv" else None)
    assert rc == 0
    assert recorded == [
        [uv, "venv", "--python", "3.12", str(venvs / "xberg")],
        [uv, "pip", "install", "--python", xpy, "-c", str(cdir / "xberg.txt"), "xberg>=1.5.0"],
        [uv, "venv", "--python", "3.12", str(venvs / "markitdown")],
        [uv, "pip", "install", "--python", mpy, "markitdown>=0.1.0"],
    ]
    err = capsys.readouterr().err
    unconstrained = [line for line in err.splitlines() if "unconstrained" in line]
    assert len(unconstrained) == 1 and unconstrained[0].startswith("markitdown:")

    rc, recorded = _record_setup(argv, lambda n: "/fake/bin/python3.12" if n == "python3.12" else None)
    assert rc == 0
    assert recorded == [
        ["/fake/bin/python3.12", "-m", "venv", str(venvs / "xberg")],
        [xpy, "-m", "pip", "install", "-c", str(cdir / "xberg.txt"), "xberg>=1.5.0"],
        ["/fake/bin/python3.12", "-m", "venv", str(venvs / "markitdown")],
        [mpy, "-m", "pip", "install", "markitdown>=0.1.0"],
    ]

    # Without the flag nothing is constrained and nothing is reported as unconstrained.
    capsys.readouterr()
    rc, recorded = _record_setup(argv[:-2], lambda n: uv if n == "uv" else None)
    assert rc == 0
    assert all("-c" not in cmd for cmd in recorded)
    assert "unconstrained" not in capsys.readouterr().err


def test_setup_venvs_without_uv_picks_a_matching_interpreter(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    venvs = tmp_path / "venvs"
    current = f"{sys.version_info.major}.{sys.version_info.minor}"
    other = "3.11" if current != "3.11" else "3.12"

    # No python<X.Y> on PATH, but the current interpreter matches: it is used.
    rc, recorded = _record_setup(
        ["setup-venvs", "--venvs-dir", str(venvs), "--engine", "xberg", "--python", current], lambda _n: None
    )
    assert rc == 0
    assert recorded[0] == [sys.executable, "-m", "venv", str(venvs / "xberg")]

    # Neither exists: exit 2 before creating anything.
    rc, recorded = _record_setup(
        ["setup-venvs", "--venvs-dir", str(venvs), "--engine", "markitdown", "--python", other], lambda _n: None
    )
    assert rc == 2
    assert recorded == []
    assert f"python{other}" in capsys.readouterr().err
    assert not venvs.exists() or not (venvs / "markitdown").exists()
