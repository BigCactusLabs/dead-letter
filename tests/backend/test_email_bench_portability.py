"""Byte-exact portability contracts for the email benchmark (Windows checkouts, CRLF drift)."""

from __future__ import annotations

from pathlib import Path
import shutil
import sys
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[2]
with patch.object(sys, "path", [str(ROOT), *sys.path]):
    from benchmarks.email_bench import charts as charts_mod, cli

BENCH_DIR = ROOT / "benchmarks" / "email_bench"
FIXTURES_DIR = BENCH_DIR / "fixtures"
RESULTS_DIR = BENCH_DIR / "results"
CHARTS_DIR = BENCH_DIR / "charts"
README_PATH = BENCH_DIR / "README.md"
QA_DIR = BENCH_DIR / "qa"


def _snapshot(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def _crlf(path: Path) -> None:
    data = path.read_bytes()
    assert b"\r\n" not in data
    path.write_bytes(data.replace(b"\n", b"\r\n"))


# --- rescore --check -------------------------------------------------------


@pytest.fixture
def results_copy(tmp_path: Path) -> Path:
    target = tmp_path / "results"
    shutil.copytree(RESULTS_DIR, target)
    return target


def _rescore(results: Path, *extra: str) -> int:
    return cli.main(["rescore", "--results-dir", str(results), "--fixtures-dir", str(FIXTURES_DIR), *extra])


def test_rescore_check_passes_on_lf_reports(results_copy: Path) -> None:
    before = _snapshot(results_copy)
    assert _rescore(results_copy, "--check") == 0
    assert _snapshot(results_copy) == before


def test_rescore_check_fails_on_crlf_report_and_rescore_restores_lf(
    results_copy: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report = results_copy / "stdlib-email.json"
    original = report.read_bytes()
    _crlf(report)
    corrupted = report.read_bytes()

    assert _rescore(results_copy, "--check") == 1
    assert "stdlib-email: differs" in capsys.readouterr().out
    assert report.read_bytes() == corrupted, "--check must not write"

    assert _rescore(results_copy) == 0
    assert report.read_bytes() == original
    assert b"\r" not in report.read_bytes()
    assert _rescore(results_copy, "--check") == 0


# --- generate --check ------------------------------------------------------


@pytest.fixture
def fixtures_copy(tmp_path: Path) -> Path:
    target = tmp_path / "fixtures"
    shutil.copytree(FIXTURES_DIR, target)
    return target


def _generate_check(out_dir: Path) -> int:
    return cli.main(["generate", "--check", "--out-dir", str(out_dir)])


def test_generate_check_passes_on_committed_fixtures_and_writes_nothing() -> None:
    before = _snapshot(FIXTURES_DIR)
    assert _generate_check(FIXTURES_DIR) == 0
    assert _snapshot(FIXTURES_DIR) == before


def test_generate_check_fails_on_one_byte_mutation(
    fixtures_copy: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = fixtures_copy / "gmail_01_two_turn_sync.eml"
    data = bytearray(target.read_bytes())
    data[-1] ^= 0x01
    target.write_bytes(bytes(data))
    before = _snapshot(fixtures_copy)
    assert _generate_check(fixtures_copy) == 1
    assert "gmail_01_two_turn_sync.eml: differs" in capsys.readouterr().out
    assert _snapshot(fixtures_copy) == before


def test_generate_check_fails_on_crlf_ground_truth(fixtures_copy: Path) -> None:
    _crlf(fixtures_copy / "ground_truth.json")
    assert _generate_check(fixtures_copy) == 1


def test_generate_check_fails_on_missing_file(fixtures_copy: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (fixtures_copy / "mbox_team_sprint.mbox").unlink()
    assert _generate_check(fixtures_copy) == 1
    assert "mbox_team_sprint.mbox: missing" in capsys.readouterr().out
    assert not (fixtures_copy / "mbox_team_sprint.mbox").exists()


def test_generate_check_fails_on_extra_file(fixtures_copy: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (fixtures_copy / "stray.eml").write_bytes(b"x")
    assert _generate_check(fixtures_copy) == 1
    assert "stray.eml: extra" in capsys.readouterr().out


def test_generate_check_errors_when_out_dir_missing(tmp_path: Path) -> None:
    missing = tmp_path / "nope"
    assert _generate_check(missing) == 2
    assert not missing.exists()


# --- render --check --------------------------------------------------------


@pytest.fixture
def render_copy(tmp_path: Path) -> tuple[Path, Path]:
    charts = tmp_path / "charts"
    shutil.copytree(CHARTS_DIR, charts)
    readme = tmp_path / "README.md"
    shutil.copyfile(README_PATH, readme)
    return charts, readme


def _render_check(charts: Path, readme: Path | None = None) -> int:
    argv = ["render", "--check", "--results-dir", str(RESULTS_DIR), "--charts-dir", str(charts)]
    if readme is not None:
        argv += ["--update-readme", "--readme", str(readme)]
    return cli.main(argv)


def test_render_check_passes_on_committed_artifacts_and_writes_nothing() -> None:
    charts_before = _snapshot(CHARTS_DIR)
    readme_before = README_PATH.read_bytes()
    assert _render_check(CHARTS_DIR) == 0
    assert _render_check(CHARTS_DIR, README_PATH) == 0
    assert _snapshot(CHARTS_DIR) == charts_before
    assert README_PATH.read_bytes() == readme_before


def test_render_check_fails_on_svg_drift(render_copy: tuple[Path, Path], capsys: pytest.CaptureFixture[str]) -> None:
    charts, readme = render_copy
    svg = charts / "scorecard.svg"
    svg.write_bytes(svg.read_bytes().replace(b"</svg>", b"<!-- drift --></svg>", 1))
    before = _snapshot(charts)
    assert _render_check(charts) == 1
    assert "scorecard.svg: differs" in capsys.readouterr().out
    assert _render_check(charts, readme) == 1
    assert _snapshot(charts) == before


def test_render_check_fails_on_crlf_svg(render_copy: tuple[Path, Path]) -> None:
    charts, readme = render_copy
    _crlf(charts / "fidelity_vs_tokens-dark.svg")
    assert _render_check(charts) == 1
    assert _render_check(charts, readme) == 1


def test_render_check_fails_on_missing_or_extra_svg(render_copy: tuple[Path, Path]) -> None:
    charts, _readme = render_copy
    (charts / "scorecard-dark.svg").unlink()
    assert _render_check(charts) == 1
    assert not (charts / "scorecard-dark.svg").exists()
    shutil.copyfile(CHARTS_DIR / "scorecard-dark.svg", charts / "scorecard-dark.svg")
    assert _render_check(charts) == 0
    (charts / "stale.svg").write_text("<svg/>", encoding="utf-8")
    assert _render_check(charts) == 1


def test_render_check_fails_on_readme_drift(render_copy: tuple[Path, Path], capsys: pytest.CaptureFixture[str]) -> None:
    charts, readme = render_copy
    assert _render_check(charts, readme) == 0
    content = readme.read_bytes()
    start = content.index(b"<!-- SCORECARD:START -->")
    readme.write_bytes(content[:start] + content[start:].replace(b"|", b"!", 1))
    drifted = readme.read_bytes()
    assert _render_check(charts) == 0, "without --update-readme only charts are checked"
    assert _render_check(charts, readme) == 1
    assert "README.md: differs" in capsys.readouterr().out
    assert readme.read_bytes() == drifted


def test_render_check_fails_on_crlf_readme(render_copy: tuple[Path, Path]) -> None:
    charts, readme = render_copy
    _crlf(readme)
    assert _render_check(charts, readme) == 1


def test_render_check_errors_without_markers_or_reports(render_copy: tuple[Path, Path], tmp_path: Path) -> None:
    charts, readme = render_copy
    readme.write_text("# no markers\n", encoding="utf-8")
    assert _render_check(charts, readme) == 2
    empty = tmp_path / "empty-results"
    empty.mkdir()
    assert cli.main(["render", "--check", "--results-dir", str(empty), "--charts-dir", str(charts)]) == 2


def test_render_check_errors_cleanly_on_inverted_markers(
    render_copy: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    charts, readme = render_copy
    inverted = "# title\n<!-- SCORECARD:END -->\nold block\n<!-- SCORECARD:START -->\nrest\n"
    readme.write_text(inverted, encoding="utf-8", newline="\n")
    assert charts_mod.update_readme_text(inverted, "tables\n") is None
    assert charts_mod.update_readme_text("<!-- SCORECARD:START -->\nx\n", "tables\n") is None
    assert _render_check(charts, readme) == 2
    assert "SCORECARD markers" in capsys.readouterr().err
    assert readme.read_text(encoding="utf-8") == inverted
    # A plain render leaves a README with inverted markers untouched instead of failing.
    assert cli.main(
        ["render", "--results-dir", str(RESULTS_DIR), "--charts-dir", str(charts), "--update-readme", "--readme", str(readme)]
    ) == 0
    assert readme.read_text(encoding="utf-8") == inverted
    ordered = "a\n<!-- SCORECARD:START -->\nold\n<!-- SCORECARD:END -->\nb\n"
    assert charts_mod.update_readme_text(ordered, "new\n") == "a\n<!-- SCORECARD:START -->\nnew\n<!-- SCORECARD:END -->\nb\n"


def test_render_without_check_writes_lf_bytes_matching_committed(tmp_path: Path) -> None:
    charts = tmp_path / "charts"
    readme = tmp_path / "README.md"
    readme.write_bytes(README_PATH.read_bytes())
    assert cli.main(
        ["render", "--results-dir", str(RESULTS_DIR), "--charts-dir", str(charts), "--update-readme", "--readme", str(readme)]
    ) == 0
    assert _snapshot(charts) == _snapshot(CHARTS_DIR)
    assert readme.read_bytes() == README_PATH.read_bytes()


# --- .gitattributes ----------------------------------------------------------


def test_gitattributes_covers_byte_exact_benchmark_artifacts() -> None:
    rules = {}
    for line in (ROOT / ".gitattributes").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            pattern, *attrs = line.split()
            rules[pattern] = attrs
    for pattern in (
        "benchmarks/email_bench/fixtures/**",
        "benchmarks/email_bench/results/outputs/*.json",
        "benchmarks/email_bench/results/*.json",
        "benchmarks/email_bench/charts/*.svg",
        "benchmarks/email_bench/external/**",
        "benchmarks/email_bench/qa/**",
        "benchmarks/fixtures/*.eml",
    ):
        assert rules.get(pattern) == ["-text"], pattern
    assert rules.get("benchmarks/email_bench/README.md") == ["text", "eol=lf"]


def test_external_corpus_files_are_byte_exact_and_metadata_is_lf() -> None:
    external = BENCH_DIR / "external"
    files = [p for p in sorted(external.rglob("*")) if p.is_file()]
    assert files
    for path in files:
        rel = path.relative_to(external).as_posix()
        if rel.startswith(("fixtures/", "upstream/")) and rel != "fixtures/ground_truth.json":
            continue  # upstream bytes are verbatim (some Stalwart fixtures are CRLF on purpose)
        assert b"\r" not in path.read_bytes(), rel


def test_committed_qa_track_files_are_lf_only() -> None:
    files = [p for p in sorted(QA_DIR.rglob("*")) if p.is_file()]
    assert {p.relative_to(QA_DIR).as_posix() for p in files} >= {"questions.json", "README.md"}
    for path in files:
        assert b"\r" not in path.read_bytes(), path


def test_qa_check_fails_on_crlf_questions_and_readme(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    qa = tmp_path / "qa"
    shutil.copytree(QA_DIR, qa)
    argv = ["qa", "check", "--qa-dir", str(qa), "--fixtures-dir", str(FIXTURES_DIR), "--results-dir", str(RESULTS_DIR)]
    assert cli.main(argv) == 0
    _crlf(qa / "README.md")
    assert cli.main(argv) == 1
    assert "README.md" in capsys.readouterr().out
    shutil.copyfile(QA_DIR / "README.md", qa / "README.md")
    _crlf(qa / "questions.json")
    assert cli.main(argv) == 1
