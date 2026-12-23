"""``dead-letter convert --json`` for one .eml file or a directory, and its error objects."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from dead_letter.backend import cli
from dead_letter.core.types import ConvertOptions, ConvertResult

from .helpers import UNKNOWN_USER, make_home_indeterminate

EML = b"From: a@example.com\nSubject: Hello there\n\nBody\n"
MBOX = b"From x Mon Jan  1 00:00:00 2024\nFrom: a@example.com\nSubject: s\n\nbody\n"
SECRET = "SECRET raw error text"


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path.resolve()
    (root / "a.eml").write_bytes(EML)
    (root / "a.mbox").write_bytes(MBOX)
    monkeypatch.chdir(root)
    return root


def _result(path: Path, *, success: bool = True, error_code: str | None = None) -> ConvertResult:
    return ConvertResult(
        source=path, output=path.with_suffix(".md") if success else None, subject=SECRET, sender=SECRET,
        date=None, attachments=[], success=success, error=None if success else SECRET, dry_run=False,
        error_code=error_code,
    )


def _envelope(capsys: pytest.CaptureFixture[str]) -> dict:
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.isascii()
    return json.loads(captured.out)


def _error(capsys: pytest.CaptureFixture[str]) -> dict:
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.isascii()
    (line,) = captured.err.splitlines()
    error = json.loads(line)
    assert set(error) == {"stage", "error_code", "hint"}
    assert error["stage"] == "convert"
    assert error["hint"]
    assert "Traceback" not in line and SECRET not in line
    return error


def test_file_success(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["convert", "a.eml", "--output", "out", "--json", "--preset", "clean"]) == 0

    envelope = _envelope(capsys)
    (output,) = (workdir / "out").iterdir()  # No implicit report.
    assert envelope == {
        "schema_version": 1, "mode": "file", "status": "succeeded", "dry_run": False, "preset": "clean",
        "input_path": str(workdir / "a.eml"), "report_path": None,
        "summary": {"total": 1, "written": 1, "skipped": 0, "errors": 0},
        "results": [{"source": "a.eml", "output": str(output), "success": True}],
    }


def test_stdout_format_is_indented_and_sorted(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["a.eml", "--json"]) == 0
    out = capsys.readouterr().out
    assert out == json.dumps(json.loads(out), ensure_ascii=True, allow_nan=False, indent=2, sort_keys=True) + "\n"


@pytest.mark.parametrize("code", [None, "html_markdown_failed"])
def test_file_failure_has_only_the_error_code(
    workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, code: str | None,
) -> None:
    monkeypatch.setattr(cli, "core_convert", lambda path, **_: _result(path, success=False, error_code=code))
    assert cli.main(["convert", "a.eml", "--json"]) == 1

    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err
    assert captured.err == ""
    envelope = json.loads(captured.out)
    assert envelope["status"] == "failed"
    assert envelope["summary"] == {"total": 1, "written": 0, "skipped": 0, "errors": 1}
    assert envelope["results"] == [
        {"source": "a.eml", "output": None, "success": False, "error_code": code or "conversion_error"},
    ]


def test_missing_file_is_a_failed_result(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["convert", "missing.eml", "--json"]) == 1
    envelope = _envelope(capsys)
    assert envelope["status"] == "failed"
    assert envelope["results"][0]["error_code"] == "conversion_error"


def test_directory_mixed_results(
    workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    inbox = workdir / "inbox"
    inbox.mkdir()

    def convert_dir(path: Path, *, output: object, options: ConvertOptions) -> list[ConvertResult]:
        return [_result(path / "one.eml"), _result(path / "sub" / "two.eml", success=False)]

    monkeypatch.setattr(cli, "core_convert_dir", convert_dir)
    assert cli.main(["convert", "inbox", "--json"]) == 1

    envelope = _envelope(capsys)
    assert envelope["mode"] == "directory"
    assert envelope["status"] == "completed_with_errors"
    assert envelope["summary"] == {"total": 2, "written": 1, "skipped": 0, "errors": 1}
    assert envelope["results"] == [
        {"source": "one.eml", "output": str(inbox / "one.md"), "success": True},
        {"source": "sub/two.eml", "output": None, "success": False, "error_code": "conversion_error"},
    ]


def test_empty_directory_succeeds(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (workdir / "empty").mkdir()
    assert cli.main(["convert", "empty", "--json"]) == 0
    envelope = _envelope(capsys)
    assert (envelope["status"], envelope["results"]) == ("succeeded", [])


def test_dry_run_counts_skipped_and_writes_nothing(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    before = sorted(workdir.rglob("*"))
    assert cli.main(["convert", "a.eml", "--output", "out", "--dry-run", "--json"]) == 0
    envelope = _envelope(capsys)
    assert envelope["dry_run"] is True
    assert envelope["summary"] == {"total": 1, "written": 0, "skipped": 1, "errors": 0}
    assert envelope["results"] == [{"source": "a.eml", "output": None, "success": True}]
    assert sorted(workdir.rglob("*")) == before


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_report_path_names_the_written_report(
    workdir: Path, capsys: pytest.CaptureFixture[str], extra: list[str],
) -> None:
    assert cli.main(["convert", "a.eml", "--output", "out", "--report", "--json", *extra]) == 0
    envelope = _envelope(capsys)
    report = Path(envelope["report_path"])
    assert report == workdir / "out" / ".dead-letter-report.json"
    assert json.loads(report.read_text(encoding="utf-8"))["summary"] == envelope["summary"]


def test_non_ascii_paths_are_escaped(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    source = workdir / "\u90ae\u4ef6 \u00e9\U0001f4e7.eml"
    source.write_bytes(EML)
    assert cli.main(["convert", str(source), "--output", "\u00fcber", "--json"]) == 0
    envelope = _envelope(capsys)  # Checks isascii().
    assert envelope["results"][0]["source"] == source.name
    assert envelope["input_path"] == str(source)
    assert Path(envelope["results"][0]["output"]).is_file()


@pytest.mark.parametrize("source", ["a.eml", "a.mbox"])
def test_json_is_never_enabled_by_a_redirected_stdout(workdir: Path, source: str) -> None:
    completed = subprocess.run(
        [sys.executable, "-m", "dead_letter.backend.cli", "convert", source, "--output", "out"],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == ""
    assert not completed.stderr.startswith("{")


@pytest.mark.parametrize(("argv", "code"), [
    (["a.eml", "--mbox-bundles"], "mbox_options_unsupported"),
    (["a.mbox", "--mbox-member", "x.mbox"], "archive_options_unsupported"),
    (["a.mbox", "--delete-eml"], "delete_eml_unsupported"),
    (["a.mbox", "--mbox-resume", "--dry-run"], "mbox_resume_unsupported"),
    (["a.zip", "--mbox-resume"], "mbox_resume_unsupported"),
    (["a.mbox", "--max-message-mib", "0"], "mbox_import_failed"),
    (["a.mbox", "--output", "one.md"], "mbox_import_failed"),
    (["a.eml", "--report", "--output", "blocked"], "output_unusable"),
    (["a.eml", "--report", "--output", "blocked/out"], "output_unusable"),
    (["a.mbox", "--dry-run", "--report", "--output", "blocked/out"], "report_write_failed"),
])
def test_refused_runs_print_one_json_error(
    workdir: Path, capsys: pytest.CaptureFixture[str], argv: list[str], code: str,
) -> None:
    (workdir / "blocked").write_text("a file in the way", encoding="utf-8")
    before = sorted(workdir.rglob("*"))
    assert cli.main(["convert", *argv]) == 1  # The same status without --json.
    captured = capsys.readouterr()
    assert captured.out == "" and not captured.err.startswith("{")

    assert cli.main(["convert", *argv, "--json"]) == 1
    assert _error(capsys)["error_code"] == code
    assert sorted(workdir.rglob("*")) == before


@pytest.mark.parametrize("argv", [
    [f"{UNKNOWN_USER}/x.eml"], [f"{UNKNOWN_USER}/x.mbox"], ["a.eml", "--output", f"{UNKNOWN_USER}/out"],
])
def test_unknown_home_is_one_json_error(
    workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, argv: list[str],
) -> None:
    make_home_indeterminate(monkeypatch)
    assert cli.main(["convert", *argv, "--json"]) == 1
    captured = capsys.readouterr()
    assert UNKNOWN_USER not in captured.err
    assert captured.out == ""
    assert json.loads(captured.err)["error_code"] == "invalid_path"


def test_non_eml_input_is_one_json_error(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (workdir / "notes.txt").write_bytes(EML)
    assert cli.main(["convert", "notes.txt", "--json"]) == 1
    assert _error(capsys)["error_code"] == "input_unusable"


@pytest.mark.parametrize(("error", "code"), [
    (OSError(SECRET), "input_unusable"), (ValueError(SECRET), "input_unusable"),
    (RuntimeError(SECRET), "convert_failed"),
])
def test_raised_errors_never_quote_the_exception(
    workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, error: Exception, code: str,
) -> None:
    def fail(*_args: object, **_kwargs: object) -> ConvertResult:
        raise error

    monkeypatch.setattr(cli, "core_convert", fail)
    assert cli.main(["convert", "a.eml", "--json"]) == 1
    assert _error(capsys)["error_code"] == code


def test_failed_report_write_is_one_json_error(
    workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*_args: object, **_kwargs: object) -> Path:
        raise OSError(SECRET)

    monkeypatch.setattr(cli, "write_report", fail)
    assert cli.main(["convert", "a.eml", "--output", "out", "--report", "--json"]) == 1
    assert _error(capsys)["error_code"] == "report_write_failed"
    assert len(list((workdir / "out").glob("*.md"))) == 1


@pytest.mark.parametrize("source", ["a.eml", "inbox"])
def test_ctrl_c_exits_130(
    workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, source: str,
) -> None:
    def interrupt(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    (workdir / "inbox").mkdir()
    monkeypatch.setattr(cli, "core_convert", interrupt)
    monkeypatch.setattr(cli, "core_convert_dir", interrupt)

    assert cli.main(["convert", source]) == 130
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"{source}: interrupted: conversion interrupted\n"

    assert cli.main(["convert", source, "--json"]) == 130
    assert _error(capsys)["error_code"] == "interrupted"


@pytest.mark.parametrize("extra", [["--preset", "bogus"], ["--strip-sig"], ["--unknown"]])
def test_parser_errors_still_exit_2(workdir: Path, capsys: pytest.CaptureFixture[str], extra: list[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["convert", "a.eml", "--json", *extra])
    assert exc_info.value.code == 2
    assert capsys.readouterr().out == ""


def test_unhandled_mime_subtype_does_not_leak_to_stderr(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    source = workdir / "unhandled.eml"
    source.write_bytes(b"From: a@example.com\nSubject: Hi\nContent-Type: text/x-secret\n\nhello\n")

    assert cli.main(["convert", str(source), "--dry-run", "--json"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert "x-secret" not in captured.err
    envelope = json.loads(captured.out)
    assert envelope["status"] == "succeeded"
    assert envelope["summary"] == {"total": 1, "written": 0, "skipped": 1, "errors": 0}


def test_icalendar_python_warnings_do_not_leak_to_stderr(workdir: Path) -> None:
    fixture = Path(__file__).resolve().parents[1] / "core" / "fixtures" / "calendar_invite.eml"
    source = workdir / "cal.eml"
    source.write_bytes(
        fixture.read_bytes().replace(
            b"DTSTART:20260306T140000Z", b"DTSTART;TZID=/PRIVATE/Europe/Berlin:20260306T140000",
        )
    )
    completed = subprocess.run(
        [sys.executable, "-m", "dead_letter.backend.cli", "convert", str(source), "--dry-run", "--json"],
        cwd=workdir, capture_output=True, timeout=60, check=False,
    )
    assert completed.returncode == 0
    assert completed.stderr == b""
    assert json.loads(completed.stdout)["status"] == "succeeded"
