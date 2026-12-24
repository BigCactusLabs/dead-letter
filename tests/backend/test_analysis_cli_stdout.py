"""``dead-letter analyze`` when its result cannot be written to stdout; no live provider access."""

import errno
import io
import json
import sys

import pytest

import dead_letter.analysis
from dead_letter.analysis import directory, service, sidecar
from dead_letter.backend import cli
from tests.backend.test_analysis_eml import email_file


class _FullStdout(io.StringIO):
    def flush(self):
        raise OSError(errno.ENOSPC, "No space left on device")


def _closed():
    stream = io.StringIO()
    stream.close()
    return stream


def _command(tmp_path, mode):
    """The arguments of one analyze mode, and the path it would write."""
    mail = tmp_path / "mail"
    mail.mkdir()
    source, output = email_file(mail), tmp_path / "output"
    path, extra = {
        "preview": (source, ["--dry-run"]), "stdout": (source, []),
        "sidecar": (source, ["--output", str(output)]), "directory": (mail, ["--output-dir", str(output)]),
    }[mode]
    return ["analyze", str(path), "--provider", "typesafe", *extra], output


@pytest.mark.parametrize("make_stdout", [lambda: None, _closed])
@pytest.mark.parametrize("mode", ["preview", "stdout", "sidecar", "directory"])
def test_missing_stdout_stops_before_reading_or_sending(tmp_path, monkeypatch, capsys, mode, make_stdout):
    def forbidden(*args, **kwargs):
        pytest.fail("the run must stop before source reads and provider preflight")

    for module in (service, sidecar, directory):
        monkeypatch.setattr(module, "preflight", forbidden)
    for name in ("prepare_eml", "analyze_to_sidecar", "analyze_directory"):
        monkeypatch.setattr(dead_letter.analysis, name, forbidden)
    monkeypatch.setattr(service, "analyze_eml", forbidden)
    argv, output = _command(tmp_path, mode)
    monkeypatch.setattr(sys, "stdout", make_stdout())

    assert cli.main(argv) == 1
    (line,) = capsys.readouterr().err.splitlines()
    error = json.loads(line)
    assert error["error_code"] == "analysis_stdout_unavailable"
    assert "discarded_fresh_result" not in error
    assert not output.exists()


def test_argument_errors_come_before_the_stdout_check(tmp_path, monkeypatch, capsys):
    argv, _ = _command(tmp_path, "stdout")
    monkeypatch.setattr(sys, "stdout", _closed())
    assert cli.main([*argv, "--budget-seconds", "301"]) == 2
    assert json.loads(capsys.readouterr().err)["error_code"] == "invalid_provider_budget"


@pytest.mark.parametrize(("mode", "status", "discarded"), [
    ("preview", None, False), ("stdout", "succeeded", True), ("stdout", "failed", False),
    ("sidecar", "succeeded", False), ("directory", "completed", False),
])
def test_failed_write_reports_whether_a_result_was_lost(tmp_path, monkeypatch, capsys, mode, status, discarded):
    async def finished(*args, **kwargs):
        if mode == "directory":
            return {"status": status, "counts": {"failed": 0}}
        return {"execution_status": status}

    monkeypatch.setattr(service, "analyze_eml", finished)
    for name in ("analyze_to_sidecar", "analyze_directory"):
        monkeypatch.setattr(dead_letter.analysis, name, finished)
    argv, _ = _command(tmp_path, mode)
    monkeypatch.setattr(sys, "stdout", _FullStdout())

    assert cli.main(argv) == 1
    (line,) = capsys.readouterr().err.splitlines()
    error = json.loads(line)
    assert error["error_code"] == "analysis_stdout_write_failed"
    assert error.get("discarded_fresh_result", False) is discarded
    assert ("saved sidecars are kept" in error["hint"]) is (mode in ("sidecar", "directory"))
