"""``dead-letter doctor`` when its report cannot be written to stdout."""

from __future__ import annotations

import errno
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from dead_letter.backend import cli


class _FullStdout(io.StringIO):
    def flush(self) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")


def _closed() -> io.StringIO:
    stream = io.StringIO()
    stream.close()
    return stream


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("dead_letter.backend.settings.default_settings_path", lambda: tmp_path / "settings.json")


@pytest.mark.parametrize(("make_stdout", "reason"), [
    (lambda: None, "stdout is unavailable"), (_closed, "stdout is unavailable"),
    (_FullStdout, "No space left on device"),
])
def test_text_report_failure_is_one_error_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], make_stdout, reason: str,
) -> None:
    monkeypatch.setattr(sys, "stdout", make_stdout())
    assert cli.main(["doctor"]) == 1
    assert capsys.readouterr().err == f"doctor: cannot write to stdout: {reason}\n"


@pytest.mark.parametrize("make_stdout", [lambda: None, _closed, _FullStdout])
def test_json_report_failure_is_one_json_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], make_stdout,
) -> None:
    monkeypatch.setattr(sys, "stdout", make_stdout())
    assert cli.main(["doctor", "--json"]) == 1
    (line,) = capsys.readouterr().err.splitlines()
    assert json.loads(line) == {
        "stage": "doctor", "error_code": "doctor_failed", "hint": "Could not write the report to stdout.",
    }


@pytest.mark.parametrize("extra", [[], ["--json"]])
def test_subprocess_closed_pipe_has_no_traceback(tmp_path: Path, extra: list[str]) -> None:
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        completed = subprocess.run(
            [sys.executable, "-m", "dead_letter.backend.cli", "doctor", *extra],
            cwd=tmp_path, stdout=write_end, stderr=subprocess.PIPE, timeout=60, check=False,
        )
    finally:
        os.close(write_end)
    assert completed.returncode == 1
    assert b"Traceback" not in completed.stderr and b"Exception ignored" not in completed.stderr
    assert len(completed.stderr.splitlines()) == 1


def test_text_report_layout(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["doctor"]) == 0
    text = capsys.readouterr().out
    assert text.startswith("\ndead-letter doctor\n\n  [ok]   Python ")
    assert text.endswith("\n\nAll checks passed.\n")
