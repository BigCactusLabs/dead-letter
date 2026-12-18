"""An unknown ~user in a CLI path argument is one stderr line, not a traceback (#402)."""

from __future__ import annotations

import json
import re
import sys
import zipfile
from pathlib import Path

import pytest

from dead_letter.backend import cli

from .helpers import UNKNOWN_USER, make_home_indeterminate

REAL_UNKNOWN_USER = "~dead_letter_real_unknown_user_402"
EML = b"From: alice@example.com\r\nTo: bob@example.com\r\nSubject: hi\r\nMessage-ID: <1@example.com>\r\n\r\nhello\r\n"
MBOX = b"From x Mon Jan  1 00:00:00 2024\nSubject: s\n\nbody\n"


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "a.eml").write_bytes(EML)
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "b.eml").write_bytes(EML)
    (tmp_path / "a.mbox").write_bytes(MBOX)
    with zipfile.ZipFile(tmp_path / "a.zip", "w") as archive:
        archive.writestr("x.mbox", MBOX)
    monkeypatch.chdir(tmp_path)
    make_home_indeterminate(monkeypatch)
    return tmp_path


CONVERT_CASES = [
    (["convert", f"{UNKNOWN_USER}/x.eml"], "x.eml", "input path"),
    ([f"{UNKNOWN_USER}/x.eml"], "x.eml", "input path"),
    (["convert", f"{UNKNOWN_USER}/mail"], "mail", "input path"),
    (["convert", f"{UNKNOWN_USER}/x.mbox"], "x.mbox", "input path"),
    (["convert", f"{UNKNOWN_USER}/x.zip"], "x.zip", "input path"),
    (["convert", UNKNOWN_USER], UNKNOWN_USER, "input path"),
    (["convert", "a.eml", "--output", f"{UNKNOWN_USER}/out"], "a.eml", "--output"),
    (["convert", "a.eml", "--output", f"{UNKNOWN_USER}/out.md"], "a.eml", "--output"),
    (["convert", "a.eml", "--report", "--output", f"{UNKNOWN_USER}/out"], "a.eml", "--output"),
    (["convert", "d", "--output", f"{UNKNOWN_USER}/out"], "d", "--output"),
    (["convert", "a.mbox", "--output", f"{UNKNOWN_USER}/out"], "a.mbox", "--output"),
    (["convert", "a.zip", "--output", f"{UNKNOWN_USER}/out"], "a.zip", "--output"),
    (["convert", "a.zip", "--mbox-staging-dir", f"{UNKNOWN_USER}/stage"], "a.zip", "--mbox-staging-dir"),
]


@pytest.mark.parametrize(("argv", "name", "label"), CONVERT_CASES)
def test_convert_unknown_home_prints_one_error_line(
    workdir: Path, capsys: pytest.CaptureFixture[str], argv: list[str], name: str, label: str,
) -> None:
    before = sorted(path.relative_to(workdir) for path in workdir.rglob("*"))

    assert cli.main(argv) == 1

    captured = capsys.readouterr()
    assert captured.err.splitlines() == [
        f"{name}: conversion_error: {label} names a home directory that cannot be determined",
    ]
    assert captured.out == ""
    # Checked before any conversion: nothing was written or moved.
    assert sorted(path.relative_to(workdir) for path in workdir.rglob("*")) == before


@pytest.mark.skipif(sys.platform == "win32", reason="Windows guesses a sibling profile for any ~user")
def test_convert_real_unknown_user_lookup_prints_one_error_line(
    workdir: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["convert", "a.eml", "--output", f"{REAL_UNKNOWN_USER}/out"]) == 1

    assert capsys.readouterr().err.splitlines() == [
        "a.eml: conversion_error: --output names a home directory that cannot be determined",
    ]


ANALYZE_CASES = [
    (["analyze", f"{UNKNOWN_USER}/x.eml", "--provider", "typesafe", "--dry-run"], "invalid_analysis_arguments", 2),
    (["analyze", "a.eml", "--provider", "typesafe", "--output", f"{UNKNOWN_USER}/o.json"],
     "analysis_output_invalid", 2),
    (["analyze", "d", "--provider", "typesafe", "--output-dir", f"{UNKNOWN_USER}/o"], "invalid_analysis_directory", 1),
]


@pytest.mark.parametrize(("argv", "code", "status"), ANALYZE_CASES)
def test_analyze_unknown_home_keeps_its_json_error_line(
    workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    argv: list[str], code: str, status: int,
) -> None:
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)

    assert cli.main(argv) == status

    (line,) = capsys.readouterr().err.splitlines()
    assert json.loads(line)["error_code"] == code
    assert not re.search(r"Traceback|RuntimeError", line)
