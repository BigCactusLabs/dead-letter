"""Benchmark hygiene gate: deterministic fixtures, fidelity checks, size ceilings."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

_BENCH_DIR = Path(__file__).resolve().parents[2] / "benchmarks"
_BENCH_FIXTURES = _BENCH_DIR / "fixtures"

_BENCH_SIGNATURE_FIXTURES = ("outlook-html__sow-thread-3", "plaintext__parking-notice")
_BENCH_ATTACHMENT_FIXTURES = (
    "attachment__sow-pdf-small",
    "attachment__sow-pdf-large",
    "attachment__logo-proofs",
)

# dead-letter Markdown length (characters) ceilings: measured value + ~2% headroom.
# These run offline. The tokenizer-based ceilings below need tiktoken's encoding
# file (downloaded on first use); None means "not yet recorded" and is skipped.
_BENCH_CHAR_CEILINGS = {
    "attachment__logo-proofs": 437,
    "attachment__sow-pdf-large": 659,
    "attachment__sow-pdf-small": 659,
    "gmail-html__webhook-thread-3": 706,
    "gmail-html__webhook-thread-4": 888,
    "html-only__ci-alert": 721,
    "newsletter__acme-weekly": 1823,
    "outlook-html__sow-thread-3": 868,
    "outlook-html__sow-thread-5": 1284,
    "plaintext__parking-notice": 317,
    "plaintext__standup-thread": 425,
}
_BENCH_TOKEN_CEILINGS: dict[str, int | None] = {
    "attachment__logo-proofs": 145,
    "attachment__sow-pdf-large": 188,
    "attachment__sow-pdf-small": 188,
    "gmail-html__webhook-thread-3": 205,
    "gmail-html__webhook-thread-4": 260,
    "html-only__ci-alert": 138,
    "newsletter__acme-weekly": 452,
    "outlook-html__sow-thread-3": 250,
    "outlook-html__sow-thread-5": 380,
    "plaintext__parking-notice": 85,
    "plaintext__standup-thread": 140,
}


def _bench_load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def _bench_gen() -> ModuleType:
    return _bench_load("_bench_generate", _BENCH_FIXTURES / "generate.py")


@pytest.fixture(scope="module")
def _bench_run() -> ModuleType:
    return _bench_load("_bench_run", _BENCH_DIR / "run.py")


@pytest.fixture(scope="module")
def _bench_rows(_bench_run: ModuleType) -> dict:
    # encoding=None: fidelity + size metrics without needing the tokenizer.
    return {r.name: r for r in _bench_run.run_rows(_BENCH_FIXTURES, encoding=None)}


def test_bench_generate_is_deterministic_and_matches_tracked(
    tmp_path: Path, _bench_gen: ModuleType
) -> None:
    first = _bench_gen.generate_all(tmp_path / "a")
    second = _bench_gen.generate_all(tmp_path / "b")
    names = sorted(p.name for p in first)
    assert len(names) == 11
    assert names == sorted(p.name for p in second)
    assert names == sorted(p.name for p in _BENCH_FIXTURES.glob("*.eml"))
    for name in names:
        data = (tmp_path / "a" / name).read_bytes()
        assert data == (tmp_path / "b" / name).read_bytes(), name
        assert data == (_BENCH_FIXTURES / name).read_bytes(), f"{name} drifted from generator"


def test_bench_generate_check_reports_drift(
    tmp_path: Path, _bench_gen: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _bench_gen.main(["--check"]) == 0
    _bench_gen.generate_all(tmp_path)
    assert _bench_gen.main(["--check", "--out-dir", str(tmp_path)]) == 0
    crlf = tmp_path / "plaintext__parking-notice.eml"
    crlf.write_bytes(crlf.read_bytes().replace(b"\n", b"\r\n"))
    (tmp_path / "plaintext__standup-thread.eml").unlink()
    (tmp_path / "stray.eml").write_bytes(b"x")
    capsys.readouterr()
    assert _bench_gen.main(["--check", "--out-dir", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "plaintext__parking-notice.eml: differs (CRLF line endings" in out
    assert "plaintext__standup-thread.eml: missing" in out
    assert "stray.eml: extra" in out
    assert "3 of 12 fixtures differ" in out
    assert _bench_gen.main(["--check", "--out-dir", str(tmp_path / "absent")]) == 2


def test_bench_fixtures_have_no_random_ids(_bench_gen: ModuleType) -> None:
    assert _bench_gen._det_id("x", "y") == _bench_gen._det_id("x", "y")
    assert _bench_gen._det_id("x", "y") != _bench_gen._det_id("x", "z")


def test_bench_fidelity_has_no_failures(_bench_rows: dict, _bench_run: ModuleType) -> None:
    assert len(_bench_rows) == 11
    for row in _bench_rows.values():
        assert not row.failed, (row.name, row.error)
        assert set(row.checks) == set(_bench_run.CHECK_NAMES)
        assert "fail" not in row.checks.values(), (row.name, row.checks)
        assert row.checks["subject_retained"] == "pass", row.name
        assert row.checks["from_retained"] == "pass", row.name


def test_bench_specific_fidelity_checks(_bench_rows: dict) -> None:
    for name in _BENCH_SIGNATURE_FIXTURES:
        assert _bench_rows[name].checks["signature_stripped"] == "pass", name
    assert _bench_rows["newsletter__acme-weekly"].checks["tracking_pixel_removed"] == "pass"
    assert _bench_rows["newsletter__acme-weekly"].checks["links_retained"] == "pass"
    assert _bench_rows["html-only__ci-alert"].checks["links_retained"] == "pass"
    for name in _BENCH_ATTACHMENT_FIXTURES:
        assert _bench_rows[name].checks["attachment_filenames_retained"] == "pass", name
    assert _bench_rows["plaintext__standup-thread"].checks["signature_stripped"] == "n/a"


def test_bench_signature_check_detects_unstripped_signature(
    _bench_run: ModuleType,
) -> None:
    from dataclasses import replace

    options = replace(_bench_run.DEFAULT_OPTIONS, strip_signatures=False)
    path = _BENCH_FIXTURES / "plaintext__parking-notice.eml"
    result = _bench_run.evaluate_fixture(path, None, options)
    assert result["fidelity"]["signature_stripped"] == "fail"


def test_bench_output_size_ceilings(_bench_rows: dict) -> None:
    assert set(_BENCH_CHAR_CEILINGS) == set(_bench_rows)
    for name, row in _bench_rows.items():
        assert row.dl_chars <= _BENCH_CHAR_CEILINGS[name], (name, row.dl_chars)
        assert row.dl_chars < row.raw_bytes, name


def test_bench_token_regression_gate(_bench_run: ModuleType) -> None:
    pytest.importorskip("tiktoken")
    try:
        enc = _bench_run.get_encoder("o200k_base")
    except _bench_run.TokenizerUnavailable as exc:
        pytest.skip(f"tokenizer unavailable offline: {exc}")
    rows = {r.name: r for r in _bench_run.run_rows(_BENCH_FIXTURES, enc)}
    assert set(_BENCH_TOKEN_CEILINGS) == set(rows)
    for name, row in rows.items():
        assert row.dead_letter is not None and row.dead_letter >= 0, name
        assert row.dead_letter < row.raw, name
        ceiling = _BENCH_TOKEN_CEILINGS[name]
        if ceiling is not None:
            assert row.dead_letter <= ceiling, (name, row.dead_letter, ceiling)


def test_bench_json_output(tmp_path: Path, _bench_run: ModuleType, _bench_rows: dict) -> None:
    out = tmp_path / "bench.json"
    rows = [_bench_rows[name] for name in sorted(_bench_rows)]
    _bench_run.write_json(out, rows, "o200k_base")
    doc = json.loads(out.read_text(encoding="utf-8"))
    for key in (
        "git_sha", "git_dirty", "timestamp_utc", "dead_letter_version",
        "encoding", "options", "fixtures",
    ):
        assert key in doc, key
    assert doc["encoding"] == "o200k_base"
    assert doc["git_dirty"] is None or isinstance(doc["git_dirty"], bool)
    assert doc["options"]["thread_mode"] == "structured"
    assert len(doc["fixtures"]) == 11
    entry = next(f for f in doc["fixtures"] if f["name"] == "newsletter__acme-weekly")
    assert set(entry["tokens"]) == {"raw", "naive_plain", "naive_html", "dead_letter"}
    assert entry["fidelity"]["tracking_pixel_removed"] == "pass"


def test_bench_attachment_names_keeps_duplicates_and_stops_at_rfc822(
    _bench_run: ModuleType,
) -> None:
    from email.message import EmailMessage

    inner = EmailMessage()
    inner["Subject"] = "Attached"
    inner.set_content("Inner body")
    inner.add_attachment(b"INNER", maintype="text", subtype="plain", filename="inner_secret.txt")

    outer = EmailMessage()
    outer["Subject"] = "Outer"
    outer.set_content("Outer body")
    outer.add_attachment(b"A", maintype="application", subtype="pdf", filename="dup.pdf")
    outer.add_attachment(b"B", maintype="application", subtype="pdf", filename="dup.pdf")
    outer.add_attachment(inner, filename="forwarded.eml")

    names = _bench_run.attachment_names(outer)
    assert names == ["dup.pdf", "dup.pdf", "forwarded.eml"]
    assert "inner_secret.txt" not in names


def test_bench_main_writes_json_and_passes(
    tmp_path: Path, _bench_run: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    class _FakeEnc:
        def encode(self, text: str, disallowed_special=()) -> list[int]:
            return list(text.split())

    monkeypatch.setattr(_bench_run, "get_encoder", lambda _name: _FakeEnc())
    out = tmp_path / "main.json"
    _bench_run.main(["--json", str(out)])
    assert "Fidelity checks" in capsys.readouterr().out
    assert json.loads(out.read_text(encoding="utf-8"))["fixtures"]
