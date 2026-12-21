"""``dead-letter convert`` reports a looping path the same on every supported Python (#407)."""

from __future__ import annotations

import sys
import zipfile
from pathlib import Path

import pytest

from dead_letter.backend import cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink loop")

EML = b"From: alice@example.com\nSubject: hi\n\nhello\n"
MBOX = b"From x Mon Jan  1 00:00:00 2024\nFrom: a@example.com\nSubject: s\n\nbody\n"
SOURCE_ERROR = "mbox_archive_error: Expected a regular exported"
FAILED = "MBOX: 0 succeeded, 1 errors"
PLANNED = "MBOX: 1 succeeded, 0 errors"


@pytest.fixture(params=["native", "python-3.12"])
def workdir(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path.resolve()
    for name in ("loop", "loop.mbox", "loop.zip", "loop.eml"):
        (root / name).symlink_to(root / name)
    (root / "a.mbox").write_bytes(MBOX)
    (root / "a.eml").write_bytes(EML)
    with zipfile.ZipFile(root / "a.zip", "w") as archive:
        archive.writestr("a.mbox", MBOX)
    if request.param == "python-3.12":
        original = Path.resolve

        def resolve(self: Path, strict: bool = False) -> Path:
            if any(part.startswith("loop") for part in self.parts):
                raise RuntimeError(f"Symlink loop from {str(self)!r}")
            return original(self, strict=strict)

        monkeypatch.setattr(Path, "resolve", resolve)
    monkeypatch.chdir(root)
    return root


@pytest.mark.parametrize(("argv", "status", "first", "last"), [
    (["loop.mbox"], 1, f"loop.mbox: {SOURCE_ERROR} MBOX file: loop.mbox", FAILED),
    (["loop.mbox", "--dry-run"], 1, f"loop.mbox: {SOURCE_ERROR} MBOX file: loop.mbox", FAILED),
    (["loop.zip"], 1, f'"loop.zip": {SOURCE_ERROR} archive file', FAILED),
    (["loop.zip", "--dry-run"], 1, f'"loop.zip": {SOURCE_ERROR} archive file', FAILED),
    (["a.mbox", "--output", "loop"], 1, "a.mbox#message-00000001: conversion_error: ", FAILED),
    (["a.mbox", "--output", "loop/out"], 1, "a.mbox#message-00000001: conversion_error: ", FAILED),
    (["a.zip", "--output", "loop"], 1, '"a.mbox#message-00000001": conversion_error: ', FAILED),
    (["a.zip", "--output", "loop/out"], 1, '"a.mbox#message-00000001": conversion_error: ', FAILED),
    (["a.mbox", "--output", "loop", "--dry-run"], 0, PLANNED, PLANNED),
    (["a.zip", "--output", "loop/out", "--dry-run"], 0, PLANNED, PLANNED),
])
def test_looping_archive_paths(
    workdir: Path, capsys: pytest.CaptureFixture[str], argv: list[str], status: int, first: str, last: str,
) -> None:
    assert cli.main(["convert", *argv]) == status

    lines = capsys.readouterr().err.splitlines()
    assert lines[0].startswith(first)
    assert lines[-1] == last
    assert len(lines) == 1 + status


@pytest.mark.parametrize("source", ["a.mbox", "a.zip"])
@pytest.mark.parametrize("output", ["loop", "loop/out"])
def test_dry_run_report_needs_a_usable_output(
    workdir: Path, capsys: pytest.CaptureFixture[str], source: str, output: str,
) -> None:
    before = sorted(workdir.iterdir())

    assert cli.main(["convert", source, "--output", output, "--dry-run", "--report"]) == 1

    (line,) = capsys.readouterr().err.splitlines()
    assert line.startswith("MBOX report could not be written: ")
    assert sorted(workdir.iterdir()) == before


@pytest.mark.parametrize(("argv", "status"), [
    (["loop.eml"], 1), (["loop/a.eml"], 1), (["loop"], 1),
    (["a.eml", "--output", "loop/out"], 1), (["a.eml", "--output", "loop/out", "--dry-run"], 0),
])
def test_looping_eml_paths_print_one_line(
    workdir: Path, capsys: pytest.CaptureFixture[str], argv: list[str], status: int,
) -> None:
    assert cli.main(["convert", *argv]) == status

    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == status
    assert all(": conversion_error: " in line for line in lines)
