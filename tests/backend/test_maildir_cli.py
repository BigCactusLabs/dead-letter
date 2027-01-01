"""``dead-letter convert`` on Maildir and Maildir++ directories."""

from __future__ import annotations

import gzip
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from dead_letter.backend import cli

SEP = ";" if sys.platform == "win32" else ":"
READ = f"1700000000.host{SEP}2,S"


def _raw(subject: str, body: str = "Body text") -> bytes:
    return f"From: a@example.com\nSubject: {subject}\n\n{body}\n".encode()


def _make(path: Path) -> Path:
    (path / "cur").mkdir(parents=True)
    (path / "new").mkdir()
    return path


def _files(directory: Path) -> list[str]:
    return sorted(path.relative_to(directory).as_posix() for path in directory.rglob("*") if path.is_file())


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path.resolve()
    box = _make(root / "Mail")
    (box / "cur" / READ).write_bytes(_raw("Read"))
    _make(box / ".Work")
    (box / ".Work" / "new" / "1700000001.host").write_bytes(_raw("Unread"))
    monkeypatch.chdir(root)
    return root


@pytest.fixture
def sources(workdir: Path) -> list[str]:
    return _files(workdir / "Mail")


def _json(capsys: pytest.CaptureFixture[str], stream: str = "out") -> dict[str, Any]:
    captured = capsys.readouterr()
    assert (captured.err if stream == "out" else captured.out) == ""
    return json.loads(getattr(captured, stream))


@pytest.mark.parametrize(
    "argv", [["convert", "Mail"], ["Mail"], ["convert", "Mail", "--input-format", "maildir"]],
)
def test_default_output_is_beside_the_maildir(
    workdir: Path, sources: list[str], capsys: pytest.CaptureFixture[str], argv: list[str],
) -> None:
    assert cli.main(argv) == 0
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "")
    assert _files(workdir / "Mail.markdown") == ["Work/unread.md", "read.md"]
    assert _files(workdir / "Mail") == sources
    markdown = (workdir / "Mail.markdown" / "read.md").read_text(encoding="utf-8")
    assert "source: 1700000000.host\nsubject: Read\n" in markdown
    assert "source_maildir:\n  folder: ''\n  subdir: cur\n  flags:\n  - seen\n  keywords: []\n" in markdown


def test_maildir_named_like_an_mbox_file(workdir: Path) -> None:
    (workdir / "Mail").rename(workdir / "export.mbox")
    assert cli.main(["convert", "export.mbox"]) == 0
    assert _files(workdir / "export.mbox.markdown") == ["Work/unread.md", "read.md"]


def test_json(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["convert", "Mail", "--output", "out", "--json", "--preset", "clean"]) == 0
    assert _json(capsys) == {
        "schema_version": 1, "mode": "maildir", "status": "succeeded", "dry_run": False, "preset": "clean",
        "input_path": str(workdir / "Mail"), "report_path": None,
        "summary": {"total": 2, "written": 2, "skipped": 0, "errors": 0},
        "results": [
            {"source": f"cur/{READ}", "output": str(workdir / "out" / "read.md"), "success": True},
            {"source": ".Work/new/1700000001.host", "output": str(workdir / "out" / "Work" / "unread.md"),
             "success": True},
        ],
    }


@pytest.mark.parametrize("output", [None, "out", "notes.md"])
def test_report_lands_in_the_output_directory(
    workdir: Path, sources: list[str], capsys: pytest.CaptureFixture[str], output: str | None,
) -> None:
    argv = ["convert", "Mail", "--report", "--json", *(["--output", output] if output else [])]
    assert cli.main(argv) == 0
    expected = workdir / (output or "Mail.markdown") / ".dead-letter-report.json"
    assert _json(capsys)["report_path"] == str(expected)
    report = json.loads(expected.read_text(encoding="utf-8"))
    assert report["job"]["input_mode"] == "maildir"
    assert [(item["source"], item["output"]) for item in report["results"]] == [
        (f"cur/{READ}", "read.md"), (".Work/new/1700000001.host", "Work/unread.md"),
    ]
    assert _files(workdir / "Mail") == sources
    assert len(list(workdir.rglob(".dead-letter-report.json"))) == 1


def test_dry_run(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["convert", "Mail", "--dry-run", "--json"]) == 0
    payload = _json(capsys)
    assert payload["summary"] == {"total": 2, "written": 0, "skipped": 2, "errors": 0}
    assert [path.name for path in workdir.iterdir()] == ["Mail"]
    assert cli.main(["convert", "Mail", "--dry-run", "--report"]) == 0
    assert _files(workdir / "Mail.markdown") == [".dead-letter-report.json"]


def test_eml_format_forces_a_plain_directory(
    workdir: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    (workdir / "Mail" / "cur" / "a.eml").write_bytes(_raw("Plain"))
    (workdir / "Mail" / "top.eml").write_bytes(_raw("Top"))
    assert cli.main(["convert", "Mail", "--input-format", "eml", "--output", "out", "--json"]) == 0
    payload = _json(capsys)
    assert payload["mode"] == "directory"
    assert [item["source"] for item in payload["results"]] == ["cur/a.eml", "top.eml"]
    assert _files(workdir / "out") == ["cur/plain.md", "top.md"]


def test_plain_directory_is_unchanged(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (workdir / "plain" / "cur").mkdir(parents=True)
    (workdir / "plain" / "a.eml").write_bytes(_raw("Plain"))
    assert cli.main(["convert", "plain", "--json", "--report"]) == 0
    payload = _json(capsys)
    assert payload["mode"] == "directory"
    assert _files(workdir / "plain") == [".dead-letter-report.json", "a.eml", "plain.md"]


def test_maildir_format_on_another_directory(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (workdir / "plain").mkdir()
    (workdir / "plain" / "a.eml").write_bytes(_raw("Plain"))
    argv = ["convert", "plain", "--input-format", "maildir", "--report"]
    assert cli.main([*argv, "--json"]) == 1
    error = _json(capsys, "err")
    assert error["error_code"] == "input_unusable"
    assert error["hint"] == "Pass a Maildir directory containing cur/ and new/, or use --input-format eml."
    assert cli.main(argv) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.startswith("plain: conversion_error: Expected a Maildir directory")
    assert sorted(path.name for path in workdir.iterdir()) == ["Mail", "plain"]


@pytest.mark.parametrize(
    ("extra", "code", "message"),
    [
        (["--delete-eml"], "delete_eml_unsupported",
         "--delete-eml is not supported for Maildir; the mailbox is always preserved"),
        (["--delete-eml", "--dry-run", "--report"], "delete_eml_unsupported",
         "--delete-eml is not supported for Maildir; the mailbox is always preserved"),
        (["--output", "Mail", "--report"], "output_inside_source",
         "--output must be a directory outside the source Maildir"),
        (["--output", "Mail/notes", "--report"], "output_inside_source",
         "--output must be a directory outside the source Maildir"),
        (["--output", "file"], "output_unusable", "--output cannot be used as a directory"),
        (["--mbox-bundles"], "mbox_options_unsupported",
         "MBOX-specific options require a .mbox or ZIP/TGZ input file"),
    ],
)
def test_refusals(
    workdir: Path, sources: list[str], capsys: pytest.CaptureFixture[str], extra: list[str], code: str, message: str,
) -> None:
    (workdir / "file").write_bytes(b"")
    argv = ["convert", "Mail", *extra]
    assert cli.main([*argv, "--json"]) == 1
    assert _json(capsys, "err")["error_code"] == code
    assert cli.main(argv) == 1
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", f"{message}\n")
    assert _files(workdir / "Mail") == sources
    assert sorted(path.name for path in workdir.iterdir()) == ["Mail", "file"]


def test_report_with_an_output_below_a_file(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (workdir / "file").write_bytes(b"")
    assert cli.main(["convert", "Mail", "--output", "file/notes", "--report", "--json"]) == 1
    assert _json(capsys, "err")["error_code"] == "output_unusable"


@pytest.mark.parametrize("value", ["maildir", "eml"])
@pytest.mark.parametrize("name", ["one.eml", "one.emlx", "box.mbox", "box.zip", "missing.eml", "missing.mbox"])
def test_input_format_needs_a_directory(
    workdir: Path, capsys: pytest.CaptureFixture[str], name: str, value: str,
) -> None:
    if not name.startswith("missing"):
        (workdir / name).write_bytes(_raw("One"))
    before = sorted(workdir.iterdir())
    assert cli.main(["convert", name, "--input-format", value, "--json"]) == 1
    error = _json(capsys, "err")
    assert error["error_code"] == "input_format_unsupported"
    assert error["hint"] == "Remove --input-format; it applies only to directory inputs."
    assert sorted(workdir.iterdir()) == before


def test_input_format_contradicts_stdout(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["convert", "Mail", "--stdout", "--input-format", "eml"]) == 2
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "--stdout cannot be combined with --input-format\n")
    assert cli.main(["convert", "Mail", "--stdout"]) == 1
    assert "not a directory" in capsys.readouterr().err


def test_input_format_value_is_checked(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        cli.main(["convert", "Mail", "--input-format", "mbox"])
    assert caught.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_compressed_message(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (workdir / "Mail" / "new" / "0.host").write_bytes(gzip.compress(_raw("Packed")))
    assert cli.main(["convert", "Mail", "--json"]) == 1
    payload = _json(capsys)
    assert payload["status"] == "completed_with_errors"
    assert payload["results"][0] == {
        "source": "new/0.host", "output": None, "success": False, "error_code": "maildir_compressed_message",
    }
    assert cli.main(["convert", "Mail"]) == 1
    assert capsys.readouterr().err == (
        "new/0.host: maildir_compressed_message: Compressed Maildir messages (gzip/bzip2/zstd/xz/lz4) "
        "are not supported; decompress first\n"
    )
