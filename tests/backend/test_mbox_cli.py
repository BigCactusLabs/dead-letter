from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time

import pytest

from dead_letter.backend import cli, mbox_cli
from dead_letter.core.mbox import MboxLimits
from dead_letter.core.mbox_import import MboxConversion
from dead_letter.core.types import ConvertOptions

POSTMARK = b"From sender@example.test Thu Jun 11 00:38:38 2020\n"
MESSAGE = b"From: alice@example.test\nSubject: Same\n\nHello\n\n"


def report_at(root):
    return json.loads((root / ".dead-letter-report.json").read_text())


def test_cli_partial_failure_report_and_source_preservation(tmp_path):
    source = tmp_path / "mail.MBOX"
    data = POSTMARK + MESSAGE + POSTMARK + POSTMARK + MESSAGE
    source.write_bytes(data)
    root = tmp_path / "out"
    assert cli.main(["convert", str(source), "--output", str(root), "--report"]) == 1
    report = report_at(root)
    assert report["job"]["status"] == "completed_with_errors"
    assert report["summary"] == {"total": 3, "written": 2, "skipped": 0, "errors": 1}
    assert [row["mbox"]["index"] for row in report["results"]] == [1, 2, 3]
    assert report["results"][1]["error"]["code"] == "mbox_empty_message"
    assert all("dead-letter-mbox-" not in str(row) for row in report["results"])
    assert source.read_bytes() == data


def test_cli_default_output_and_bare_path(tmp_path):
    source = tmp_path / "mail.mbox"
    source.write_bytes(POSTMARK + MESSAGE)
    assert cli.main([str(source), "--report"]) == 0
    assert report_at(source.with_suffix(".markdown"))["summary"]["written"] == 1


def test_dry_run_report_is_explicit_only_output(tmp_path):
    source = tmp_path / "mail.mbox"
    source.write_bytes(POSTMARK + MESSAGE)
    root = tmp_path / "out"
    assert cli.main([str(source), "--output", str(root), "--dry-run"]) == 0
    assert not root.exists()
    assert cli.main([str(source), "--output", str(root), "--dry-run", "--report"]) == 0
    assert list(root.iterdir()) == [root / ".dead-letter-report.json"]
    assert report_at(root)["summary"]["skipped"] == 1


@pytest.mark.parametrize("extra", [
    ["--delete-eml"], ["--delete-eml", "--dry-run"], ["--max-message-mib", "0"],
])
def test_cli_rejects_destructive_or_invalid_options(tmp_path, extra):
    source = tmp_path / "mail.mbox"
    source.write_bytes(POSTMARK + MESSAGE)
    assert cli.main([str(source), *extra]) == 1
    assert source.exists()


def test_output_file_rejected(tmp_path):
    source = tmp_path / "mail.mbox"
    source.write_bytes(POSTMARK + MESSAGE)
    assert cli.main([str(source), "--output", str(tmp_path / "one.md")]) == 1
    assert not (tmp_path / "one.md").exists()


def test_missing_archive_fatal_report(tmp_path):
    root = tmp_path / "out"
    assert cli.main([str(tmp_path / "missing.mbox"), "--output", str(root), "--report"]) == 1
    assert report_at(root)["job"]["status"] == "failed"
    assert report_at(root)["results"][0]["error"]["code"] == "mbox_archive_error"


def test_bundles_and_unescape_options(tmp_path):
    source = tmp_path / "mail.mbox"
    source.write_bytes(POSTMARK + MESSAGE + b">From quoted\n")
    root = tmp_path / "out"
    assert cli.main([str(source), "--output", str(root), "--mbox-bundles", "--mbox-unescape", "mboxrd", "--report"]) == 0
    report = report_at(root)
    assert report["mbox_options"]["unescape"] == "mboxrd"
    assert report["mbox_options"]["bundles"] is True
    assert b"\nFrom quoted\n" in (root / report["results"][0]["output"]).with_name("source.eml").read_bytes()


def test_interruption_publishes_partial_report_and_closes_iterator(tmp_path, monkeypatch):
    closed = []

    def interrupted(*args, **kwargs):
        try:
            yield MboxConversion("mail.mbox#message-00000001", None, True, {"index": 1})
            raise KeyboardInterrupt
        finally:
            closed.append(True)

    monkeypatch.setattr(mbox_cli, "convert_mbox", interrupted)
    source = tmp_path / "mail.mbox"
    source.write_bytes(POSTMARK + MESSAGE)
    root = tmp_path / "out"
    assert cli.main([str(source), "--output", str(root), "--report"]) == 130
    report = report_at(root)
    assert report["job"]["status"] == "interrupted"
    assert len(report["results"]) == 1
    assert closed == [True]


def _interrupt_before_first_message(*args, **kwargs):
    if False:
        yield
    raise KeyboardInterrupt


def test_interrupt_after_limits_before_first_message_publishes_empty_report(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(mbox_cli, "convert_mbox", _interrupt_before_first_message)
    source = tmp_path / "mail.mbox"
    source.write_bytes(POSTMARK + MESSAGE)
    root = tmp_path / "out"

    result = mbox_cli.run_mbox(source, output=str(root), options=ConvertOptions(report=True))

    assert result == 130
    assert capsys.readouterr().err == "MBOX: 0 succeeded, 0 errors (interrupted)\n"
    report = report_at(root)
    assert report["job"]["status"] == "interrupted"
    assert report["summary"] == {"total": 0, "written": 0, "skipped": 0, "errors": 0}


def test_interrupt_before_limits_publishes_empty_report_with_import_options(tmp_path, monkeypatch, capsys):
    def interrupt_limits(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(mbox_cli, "MboxLimits", interrupt_limits)
    source = tmp_path / "mail.mbox"
    source.write_bytes(POSTMARK + MESSAGE)
    root = tmp_path / "out"

    result = mbox_cli.run_mbox(
        source, output=str(root), options=ConvertOptions(report=True), max_message_mib=7,
    )

    assert result == 130
    assert capsys.readouterr().err == "MBOX: 0 succeeded, 0 errors (interrupted)\n"
    report = report_at(root)
    assert report["job"]["status"] == "interrupted"
    assert report["summary"] == {"total": 0, "written": 0, "skipped": 0, "errors": 0}
    assert report["mbox_options"]["max_message_bytes"] == 7 * 1024 * 1024
    assert report["mbox_options"]["max_line_bytes"] == MboxLimits().max_line_bytes


def test_interrupt_before_limits_without_report_matches_interrupt_before_first_message(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(mbox_cli, "convert_mbox", _interrupt_before_first_message)
    source = tmp_path / "mail.mbox"
    source.write_bytes(POSTMARK + MESSAGE)
    options = ConvertOptions(report=False)

    after_limits = mbox_cli.run_mbox(source, output=None, options=options)
    after_limits_stderr = capsys.readouterr().err

    def interrupt_limits(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(mbox_cli, "MboxLimits", interrupt_limits)
    before_limits = mbox_cli.run_mbox(source, output=None, options=options)

    assert before_limits == after_limits == 130
    assert capsys.readouterr().err == after_limits_stderr


def test_invalid_mbox_limits_keep_import_error_without_report(tmp_path, monkeypatch, capsys):
    def invalid_limits(*args, **kwargs):
        raise ValueError("invalid size")

    monkeypatch.setattr(mbox_cli, "MboxLimits", invalid_limits)
    root = tmp_path / "out"

    result = mbox_cli.run_mbox(
        tmp_path / "mail.mbox", output=str(root), options=ConvertOptions(report=True),
    )

    assert result == 1
    assert capsys.readouterr().err == "MBOX import failed: invalid size\n"
    assert not root.exists()


def test_mbox_flags_are_not_silently_ignored_for_eml(tmp_path):
    source = tmp_path / "mail.eml"
    source.write_bytes(MESSAGE)
    assert cli.main([str(source), "--mbox-bundles"]) == 1


def _envelope(capsys):
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.isascii()
    return json.loads(captured.out)


def _item(index, *, success=True, output=None):
    error = None if success else {"code": "synthetic_error", "message": "SECRET", "stage": "core"}
    return MboxConversion(f"mail.mbox#message-{index:08d}", output, success, {"index": index}, error=error)


def test_json_success(tmp_path, capsys):
    source = tmp_path / "mail.mbox"
    source.write_bytes(POSTMARK + MESSAGE)
    root = tmp_path / "out"
    assert cli.main([str(source), "--output", str(root), "--mbox-bundles", "--preset", "raw", "--json"]) == 0
    envelope = _envelope(capsys)
    assert envelope.pop("duration_ms") >= 0
    assert envelope == {
        "schema_version": 1, "mode": "mbox", "status": "succeeded", "archive_fatal": False, "dry_run": False,
        "bundles": True, "resume": False, "preset": "raw", "input_path": str(source.resolve()),
        "output_root": str(root.resolve()), "report_path": None,
        "summary": {"processed": 1, "written": 1, "skipped": 0, "errors": 0},
        "failures": [], "omitted_failures": 0, "recovery_counts": None,
    }
    assert not (root / ".dead-letter-report.json").exists()


@pytest.mark.parametrize("dry_run", [False, True])
def test_json_partial_failure_matches_the_report(tmp_path, capsys, dry_run):
    source = tmp_path / "mail.mbox"
    source.write_bytes(POSTMARK + MESSAGE + POSTMARK + POSTMARK + MESSAGE)
    root = tmp_path / "out"
    extra = ["--dry-run"] if dry_run else []
    assert cli.main([str(source), "--output", str(root), "--report", "--json", *extra]) == 1
    envelope = _envelope(capsys)
    assert envelope["status"] == "completed_with_errors"
    assert envelope["archive_fatal"] is False
    assert envelope["failures"] == [{"index": 2, "error_code": "mbox_empty_message"}]
    done = {"written": 0, "skipped": 2} if dry_run else {"written": 2, "skipped": 0}
    assert envelope["summary"] == {"processed": 3, **done, "errors": 1}
    assert envelope["report_path"] == str(root.resolve() / ".dead-letter-report.json")
    summary = report_at(root)["summary"]
    assert summary.pop("total") == envelope["summary"].pop("processed")
    assert summary == envelope["summary"]


def test_json_failures_are_capped_and_results_are_not_kept(tmp_path, monkeypatch, capsys):
    import weakref

    class Tracked(MboxConversion):  # Unslotted, so it can be weakly referenced.
        pass

    alive = weakref.WeakValueDictionary()
    peak = 0

    def many(*args, **kwargs):
        nonlocal peak
        for index in range(1, 501):
            item = Tracked("m", None, False, {"index": index}, error={"code": "synthetic_error", "message": "SECRET"})
            alive[index] = item
            yield item
            del item
            peak = max(peak, len(alive))
        yield _item(501, output=tmp_path.resolve() / "out" / "x.md")

    monkeypatch.setattr(mbox_cli, "convert_mbox", many)
    assert mbox_cli.run_mbox(
        tmp_path / "mail.mbox", output=str(tmp_path / "out"), options=ConvertOptions(), json_output=True,
    ) == 1
    envelope = _envelope(capsys)
    assert "SECRET" not in json.dumps(envelope)
    assert envelope["status"] == "completed_with_errors"
    assert envelope["summary"] == {"processed": 501, "written": 1, "skipped": 0, "errors": 500}
    assert envelope["failures"] == [
        {"index": index, "error_code": "synthetic_error"} for index in range(1, mbox_cli.CLI_MAX_MBOX_JSON_FAILURES + 1)
    ]
    assert mbox_cli.CLI_MAX_MBOX_JSON_FAILURES == 20
    assert envelope["omitted_failures"] == 480
    assert peak <= 2


def test_json_all_messages_failed_is_not_archive_fatal(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(mbox_cli, "convert_mbox", lambda *a, **k: (_item(i, success=False) for i in (1, 2)))
    assert cli.main([str(tmp_path / "mail.mbox"), "--json"]) == 1
    envelope = _envelope(capsys)
    assert (envelope["status"], envelope["archive_fatal"]) == ("failed", False)


@pytest.mark.parametrize(("name", "data", "mode", "code"), [
    ("missing.mbox", None, "mbox", "mbox_archive_error"),
    ("missing.zip", None, "archive", "mbox_archive_error"),
    ("corrupt.zip", b"not a zip", "archive", "mbox_archive_unsupported"),
])
def test_json_archive_fatal(tmp_path, capsys, name, data, mode, code):
    source = tmp_path / name
    if data is not None:
        source.write_bytes(data)
    assert cli.main([str(source), "--output", str(tmp_path / "out"), "--json"]) == 1
    envelope = _envelope(capsys)
    assert (envelope["mode"], envelope["status"], envelope["archive_fatal"]) == (mode, "failed", True)
    assert envelope["failures"] == [{"index": None, "error_code": code}]


def test_json_compressed_archive_with_non_ascii_name(tmp_path, capsys):
    import zipfile
    source = tmp_path / "\u90ae\u4ef6.zip"
    with zipfile.ZipFile(source, "w") as container:
        container.writestr("mail.mbox", POSTMARK + MESSAGE)
    assert cli.main([str(source), "--output", str(tmp_path / "out"), "--json"]) == 0
    envelope = _envelope(capsys)
    assert (envelope["mode"], envelope["status"]) == ("archive", "succeeded")
    assert envelope["input_path"] == str(source.resolve())
    assert envelope["summary"]["written"] == 1


def test_json_resume_reports_recovery_and_the_actual_report_path(tmp_path, capsys):
    source = tmp_path / "mail.mbox"
    source.write_bytes(POSTMARK + MESSAGE)
    root = tmp_path / "out"
    args = [str(source), "--output", str(root), "--mbox-resume", "--report", "--json"]
    assert cli.main(args) == 0
    first = _envelope(capsys)
    assert first["resume"] is True
    assert first["recovery_counts"] == {"new": 1, "reused": 0, "recovered": 0, "retried": 0}
    assert cli.main(args) == 0
    second = _envelope(capsys)
    assert second["recovery_counts"] == {"new": 0, "reused": 1, "recovered": 0, "retried": 0}
    assert first["report_path"] == str(root.resolve() / ".dead-letter-report.json")
    assert second["report_path"] == str(root.resolve() / ".dead-letter-report-2.json")
    assert all((root / name).is_file() for name in (".dead-letter-report.json", ".dead-letter-report-2.json"))


def _interrupted_after_one(*args, **kwargs):
    yield _item(1)
    raise KeyboardInterrupt


@pytest.mark.parametrize("report", [False, True])
def test_json_ctrl_c_prints_one_interrupted_envelope(tmp_path, monkeypatch, capsys, report):
    monkeypatch.setattr(mbox_cli, "convert_mbox", _interrupted_after_one)
    root = tmp_path / "out"
    extra = ["--report"] if report else []
    assert cli.main([str(tmp_path / "mail.mbox"), "--output", str(root), "--json", *extra]) == 130
    envelope = _envelope(capsys)
    assert envelope["status"] == "interrupted"
    assert envelope["summary"] == {"processed": 1, "written": 0, "skipped": 1, "errors": 0}
    assert (envelope["report_path"] is not None) is report
    if report:
        assert report_at(root)["job"]["status"] == "interrupted"


@pytest.mark.parametrize("target", ["StreamingReport", "_finish_report"])
def test_json_ctrl_c_outside_the_import_loop_still_prints_the_envelope(tmp_path, monkeypatch, capsys, target):
    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    source = tmp_path / "mail.mbox"
    source.write_bytes(POSTMARK + MESSAGE)
    monkeypatch.setattr(mbox_cli, target, interrupt)
    assert cli.main([str(source), "--output", str(tmp_path / "out"), "--report", "--json"]) == 130
    envelope = _envelope(capsys)
    assert (envelope["status"], envelope["report_path"]) == ("interrupted", None)


def test_json_interrupted_run_keeps_its_envelope_when_the_report_fails(tmp_path, monkeypatch, capsys):
    def fail(*args, **kwargs):
        raise OSError("SECRET")

    monkeypatch.setattr(mbox_cli, "convert_mbox", _interrupted_after_one)
    monkeypatch.setattr(mbox_cli, "_finish_report", fail)
    args = [str(tmp_path / "mail.mbox"), "--output", str(tmp_path / "out"), "--report"]
    assert cli.main(args) == 1
    capsys.readouterr()
    assert cli.main([*args, "--json"]) == 1  # The same status as the text output.
    captured = capsys.readouterr()
    assert json.loads(captured.out)["status"] == "interrupted"
    assert json.loads(captured.err)["error_code"] == "report_write_failed"
    assert "SECRET" not in captured.err


def test_json_budget_error_keeps_its_own_code(tmp_path, monkeypatch, capsys):
    from dead_letter.core.mbox_isolation import MboxBudgetError

    def refuse(*args, **kwargs):
        raise MboxBudgetError("synthetic_budget", "SECRET")
        yield

    monkeypatch.setattr(mbox_cli, "convert_mbox", refuse)
    assert cli.main([str(tmp_path / "mail.mbox"), "--json"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert json.loads(captured.err)["error_code"] == "synthetic_budget"
    assert "SECRET" not in captured.err


_TERMINATED = """
import sys, time
from pathlib import Path
from dead_letter.backend import cli, mbox_cli
from dead_letter.core.mbox_import import MboxConversion
def convert(*args, **kwargs):
    yield MboxConversion("m", None, True, {"index": 1})
    Path(sys.argv[1]).touch()
    time.sleep(30)
mbox_cli.convert_mbox = convert
raise SystemExit(cli.main(sys.argv[2:]))
"""


@pytest.mark.skipif(os.name != "posix", reason="POSIX termination signals")
@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP"])
def test_json_envelope_is_out_before_the_termination_signal_ends_the_process(tmp_path, name):
    signum = getattr(signal, name)
    ready = tmp_path / "ready"
    root = tmp_path / "out"
    # stdout is a pipe, so an unflushed envelope would be lost with the process.
    process = subprocess.Popen(
        [sys.executable, "-c", _TERMINATED, str(ready), "convert", str(tmp_path / "mail.mbox"),
         "--output", str(root), "--report", "--json"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        deadline = time.monotonic() + 20
        while not ready.exists():
            assert process.poll() is None, "CLI exited before it was signalled"
            assert time.monotonic() < deadline, "conversion never started"
            time.sleep(0.02)
        process.send_signal(signum)
        out, err = process.communicate(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
    assert process.returncode == -signum
    assert err == ""
    envelope = json.loads(out)  # Exactly one JSON document.
    assert envelope["status"] == "interrupted"
    assert envelope["summary"]["processed"] == 1
    assert envelope["report_path"] == str(root.resolve() / ".dead-letter-report.json")
    assert report_at(root)["job"]["status"] == "interrupted"


def test_json_unhandled_mime_subtype_in_mbox_does_not_leak_to_stderr(tmp_path, capsys):
    source = tmp_path / "mail.mbox"
    source.write_bytes(POSTMARK + b"From: a@example.test\nSubject: Hi\nContent-Type: text/x-secret\n\nhello\n\n")
    assert cli.main(["convert", str(source), "--dry-run", "--json"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert "x-secret" not in captured.err
    assert json.loads(captured.out)["status"] == "succeeded"


@pytest.mark.parametrize("interrupted", [False, True])
def test_json_buffered_spool_enospc_emits_single_report_error(tmp_path, monkeypatch, capsys, interrupted):
    import errno
    import io
    from dead_letter.core import stream_report as sr

    class FailingRaw(io.BytesIO):
        def write(self, b):
            raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(sr.tempfile, "TemporaryFile", lambda mode="w+b": io.BufferedRandom(FailingRaw()))
    if interrupted:
        monkeypatch.setattr(mbox_cli, "convert_mbox", _interrupted_after_one)
    else:
        def one_ok(*args, **kwargs):
            yield MboxConversion("m", None, True, {"index": 1})

        monkeypatch.setattr(mbox_cli, "convert_mbox", one_ok)

    source = tmp_path / "mail.mbox"
    source.write_bytes(POSTMARK + MESSAGE)
    assert cli.main([str(source), "--output", str(tmp_path / "out"), "--report", "--json"]) == 1
    captured = capsys.readouterr()
    (err_line,) = captured.err.splitlines()
    assert json.loads(err_line)["error_code"] == "report_write_failed"
    if interrupted:
        envelope = json.loads(captured.out)
        assert envelope["status"] == "interrupted"
        assert envelope["report_path"] is None
    else:
        assert captured.out == ""


def test_json_ctrl_c_during_serialization_still_emits_single_interrupted_envelope(tmp_path, monkeypatch, capsys):
    real_format = mbox_cli._format_json
    calls = 0

    def flaky_format(payload):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise KeyboardInterrupt
        return real_format(payload)

    monkeypatch.setattr(mbox_cli, "_format_json", flaky_format)
    source = tmp_path / "mail.mbox"
    source.write_bytes(POSTMARK + MESSAGE)
    assert cli.main([str(source), "--dry-run", "--json"]) == 130
    captured = capsys.readouterr()
    assert captured.err == ""
    envelope = json.loads(captured.out)
    assert envelope["status"] == "interrupted"
    assert calls == 2


def test_json_interrupt_during_record_loop_never_splits_counts_and_samples(tmp_path, monkeypatch, capsys):
    def one_failed_resumed(*args, **kwargs):
        item = MboxConversion(
            "mail.mbox#message-00000001", None, False, {"index": 1},
            error={"code": "conversion_error", "message": "bad", "stage": "core"},
        )
        item.recovery = {"status": "new"}  # type: ignore[attr-defined]
        yield item

    class InterruptOnAppend:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def append(self, entry):
            raise KeyboardInterrupt

        def finish(self, root, **kwargs):
            assert kwargs["status"] == "interrupted"
            return root / ".dead-letter-report.json"

    monkeypatch.setattr(mbox_cli, "convert_mbox", one_failed_resumed)
    monkeypatch.setattr(mbox_cli, "StreamingReport", InterruptOnAppend)
    source = tmp_path / "mail.mbox"
    source.write_bytes(POSTMARK + MESSAGE)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    assert cli.main([str(source), "--output", str(out_dir), "--mbox-resume", "--report", "--json"]) == 130
    captured = capsys.readouterr()
    assert captured.err == ""
    envelope = json.loads(captured.out)
    assert envelope["status"] == "interrupted"
    assert envelope["summary"]["errors"] == 1
    assert envelope["failures"] == [{"index": 1, "error_code": "conversion_error"}]
    assert envelope["omitted_failures"] == 0
    assert envelope["recovery_counts"] == {"new": 1, "reused": 0, "recovered": 0, "retried": 0}


def test_json_interrupt_mid_accounting_never_splits_record_state(tmp_path, monkeypatch, capsys):
    """Raising KeyboardInterrupt at any line during record prep sees either 0 or 1 complete record."""
    from pathlib import Path

    def one_failed_resumed(*args, **kwargs):
        item = MboxConversion(
            "mail.mbox#message-00000001", None, False, {"index": 1},
            error={"code": "conversion_error", "message": "bad", "stage": "core"},
        )
        item.recovery = {"status": "new"}  # type: ignore[attr-defined]
        yield item

    monkeypatch.setattr(mbox_cli, "convert_mbox", one_failed_resumed)
    source = tmp_path / "mail.mbox"
    source.write_bytes(POSTMARK + MESSAGE)
    mbox_file = str(Path(mbox_cli.__file__).resolve())
    code_lines = Path(mbox_file).read_text(encoding="utf-8").splitlines()
    start_line = next(i + 1 for i, ln in enumerate(code_lines) if "next_fatal = fatal" in ln)
    mid_line = next(i + 1 for i, ln in enumerate(code_lines) if "slot = _RECOVERY_INDEX[" in ln)
    end_line = next(i + 1 for i, ln in enumerate(code_lines) if "state = (next_written," in ln)
    assert start_line < mid_line < end_line

    for target_line in (start_line, mid_line, end_line):
        fired = False

        def tracer(frame, event, arg, *, stop_at=target_line):
            nonlocal fired
            if (not fired and event == "line" and frame.f_code.co_filename == mbox_file
                    and frame.f_lineno == stop_at):
                fired = True
                raise KeyboardInterrupt
            return tracer

        sys.settrace(tracer)
        try:
            rc = cli.main([str(source), "--output", str(tmp_path / f"out-{target_line}"), "--mbox-resume", "--json"])
        finally:
            sys.settrace(None)
        assert fired
        assert rc == 130
        envelope = _envelope(capsys)
        assert envelope["status"] == "interrupted"
        assert envelope["summary"] == {"processed": 0, "written": 0, "skipped": 0, "errors": 0}
        assert envelope["failures"] == []
        assert envelope["omitted_failures"] == 0
        assert envelope["recovery_counts"] == {"new": 0, "reused": 0, "recovered": 0, "retried": 0}


_TERMINATED_DURING_SERIALIZE = """
import json, signal, sys
from dead_letter.backend import cli, mbox_cli
real_dumps = json.dumps
fired = False
def hooked(obj, *args, **kwargs):
    global fired
    if not fired and isinstance(obj, dict) and obj.get("mode") == "mbox":
        fired = True
        signal.raise_signal(signal.SIGTERM)
    return real_dumps(obj, *args, **kwargs)
json.dumps = hooked
def empty(*args, **kwargs):
    if False:
        yield
mbox_cli.convert_mbox = empty
raise SystemExit(cli.main(sys.argv[1:]))
"""

_TERMINATED_WITH_REPORT_FAIL = """
import sys, time
from pathlib import Path
from dead_letter.backend import cli, mbox_cli
from dead_letter.core.mbox_import import MboxConversion
def convert(*args, **kwargs):
    yield MboxConversion("m", None, True, {"index": 1})
    Path(sys.argv[1]).touch()
    time.sleep(30)
def fail_report(*args, **kwargs):
    raise OSError("disk full")
mbox_cli.convert_mbox = convert
mbox_cli._finish_report = fail_report
raise SystemExit(cli.main(sys.argv[2:]))
"""


@pytest.mark.skipif(os.name != "posix", reason="POSIX termination signals")
def test_json_sigterm_during_serialization_still_flushes_interrupted_envelope(tmp_path):
    completed = subprocess.run(
        [sys.executable, "-c", _TERMINATED_DURING_SERIALIZE, "convert", str(tmp_path / "mail.mbox"), "--json"],
        capture_output=True, text=True, timeout=20, check=False,
    )
    assert completed.returncode == -signal.SIGTERM
    assert completed.stderr == ""
    envelope = json.loads(completed.stdout)
    assert envelope["status"] == "interrupted"


@pytest.mark.skipif(os.name != "posix", reason="POSIX termination signals")
def test_json_sigterm_with_failing_report_emits_both_streams_and_ends_with_signal(tmp_path):
    ready = tmp_path / "ready"
    root = tmp_path / "out"
    process = subprocess.Popen(
        [sys.executable, "-c", _TERMINATED_WITH_REPORT_FAIL, str(ready), "convert", str(tmp_path / "mail.mbox"),
         "--output", str(root), "--report", "--json"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        deadline = time.monotonic() + 20
        while not ready.exists():
            assert process.poll() is None, "CLI exited before it was signalled"
            assert time.monotonic() < deadline, "conversion never started"
            time.sleep(0.02)
        process.send_signal(signal.SIGTERM)
        out, err = process.communicate(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
    assert process.returncode == -signal.SIGTERM
    assert json.loads(out)["status"] == "interrupted"
    (err_line,) = err.splitlines()
    assert json.loads(err_line)["error_code"] == "report_write_failed"


def test_json_sigint_during_terminal_write_completes_single_envelope(tmp_path, monkeypatch):
    import io

    buf = io.StringIO()
    fired = False

    class InterruptingStdout:
        def write(self, text: str) -> int:
            nonlocal fired
            if not fired:
                fired = True
                signal.raise_signal(signal.SIGINT)
            return buf.write(text)

        def flush(self) -> None:
            buf.flush()

    monkeypatch.setattr(sys, "stdout", InterruptingStdout())
    source = tmp_path / "mail.mbox"
    source.write_bytes(POSTMARK + MESSAGE)
    assert cli.main([str(source), "--dry-run", "--json"]) == 130
    assert fired
    envelope = json.loads(buf.getvalue())
    assert envelope["mode"] == "mbox"
    assert envelope["summary"] == {"processed": 1, "written": 0, "skipped": 1, "errors": 0}
