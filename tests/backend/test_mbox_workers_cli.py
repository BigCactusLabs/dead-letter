"""--mbox-workers: parsing, refusals, and what reaches the importer and the report."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
import time
import zipfile

import pytest

from dead_letter.backend import cli
from dead_letter.core import mbox_isolation as isolation

POSTMARK = b"From sender@example.test Thu Jun 11 00:38:38 2020\n"
MAIL = b"".join(
    POSTMARK + f"From: alice@example.test\nSubject: Same {n}\n\nHello {n}\n\n".encode() for n in range(1, 4)
)


@pytest.fixture
def mbox(tmp_path):
    source = tmp_path / "mail.mbox"
    source.write_bytes(MAIL)
    return source


@pytest.fixture
def batches(monkeypatch):
    seen, real = [], isolation._run_worker_batch

    def recorded(jobs, **kwargs):
        seen.append(len(jobs))
        return real(jobs, **kwargs)

    monkeypatch.setattr(isolation, "_run_worker_batch", recorded)
    return seen


def convert(source, root, *flags):
    return cli.main(["convert", str(source), "--output", str(root), *flags])


def report_options(root):
    return json.loads((root / ".dead-letter-report.json").read_text(encoding="utf-8"))["mbox_options"]


@pytest.mark.parametrize("value, cpus, workers, expected", [
    ("2", 8, 2, [2, 1]), ("auto", 8, 4, [3]), ("auto", 1, 1, []), ("1", 8, 1, []),
])
def test_workers_reach_the_importer_and_the_report(tmp_path, mbox, batches, monkeypatch, value, cpus, workers, expected):
    monkeypatch.setattr(isolation.os, "cpu_count", lambda: cpus)
    root = tmp_path / "out"
    assert convert(mbox, root, "--report", "--mbox-timeout", "30", "--mbox-workers", value) == 0
    assert batches == expected and len(list(root.glob("*.md"))) == 3
    assert report_options(root)["workers"] == workers


def test_default_worker_mode_reports_one_worker(tmp_path, mbox, batches):
    root = tmp_path / "out"
    assert convert(mbox, root, "--report", "--mbox-timeout", "30") == 0
    assert report_options(root)["workers"] == 1 and batches == []


@pytest.mark.parametrize("flags", [(), ("--mbox-workers", "1")])
def test_one_worker_without_a_timeout_stays_in_process(tmp_path, mbox, monkeypatch, flags):
    monkeypatch.setattr(isolation, "_run_worker", lambda *_a, **_k: pytest.fail("no worker was requested"))
    root = tmp_path / "out"
    assert convert(mbox, root, "--report", *flags) == 0
    assert report_options(root)["workers"] is None


@pytest.mark.parametrize("json_output", [False, True])
@pytest.mark.parametrize("flags, message", [
    (("--mbox-workers", "2"), "require worker mode"),
    (("--mbox-workers", "auto"), "require worker mode"),
    *((("--mbox-timeout", "30", "--mbox-workers", value), "between 1 and 32") for value in ("0", "-1", "33", "99")),
])
@pytest.mark.parametrize("compressed", [False, True])
def test_unusable_workers_exit_1_before_outputs(tmp_path, mbox, monkeypatch, capsys, json_output, flags, message, compressed):
    monkeypatch.setattr(isolation.os, "cpu_count", lambda: 1)
    source, root, staging = mbox, tmp_path / "out", tmp_path / "staging"
    staging.mkdir()
    if compressed:
        source = tmp_path / "takeout.zip"
        with zipfile.ZipFile(source, "w") as out:
            out.writestr("mail.mbox", MAIL)
        flags = (*flags, "--mbox-staging-dir", str(staging))
    assert convert(source, root, "--report", *flags, *(["--json"] * json_output)) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and not root.exists() and not list(staging.iterdir())
    if json_output:
        assert json.loads(captured.err)["error_code"] == "mbox_import_failed"
    else:
        assert message in captured.err


@pytest.mark.parametrize("value", ["nope", "", "2.5", "AUTO", "auto4"])
def test_malformed_workers_exit_2(tmp_path, mbox, capsys, value):
    with pytest.raises(SystemExit) as error:
        convert(mbox, tmp_path / "out", "--mbox-timeout", "30", f"--mbox-workers={value}")
    assert error.value.code == 2
    assert "--mbox-workers" in capsys.readouterr().err and not (tmp_path / "out").exists()


@pytest.mark.parametrize("value", ["1", "2", "auto"])
@pytest.mark.parametrize("directory", [False, True])
def test_eml_input_refuses_workers(tmp_path, capsys, value, directory):
    folder = tmp_path / "mail"
    folder.mkdir()
    (folder / "a.eml").write_bytes(b"Subject: x\n\nBody\n")
    source = folder if directory else folder / "a.eml"
    assert convert(source, tmp_path / "out", "--mbox-workers", value, "--json") == 1
    assert json.loads(capsys.readouterr().err)["error_code"] == "mbox_options_unsupported"
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("value", ["1", "auto"])
def test_stdout_refuses_workers(tmp_path, capsys, value):
    source = tmp_path / "a.eml"
    source.write_bytes(b"Subject: x\n\nBody\n")
    assert cli.main(["convert", str(source), "--stdout", "--mbox-workers", value]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "--mbox-workers" in captured.err


def test_archive_input_runs_parallel_workers(tmp_path, batches, capsys):
    source, root = tmp_path / "takeout.zip", tmp_path / "out"
    with zipfile.ZipFile(source, "w") as out:
        out.writestr("Takeout/Mail/All mail.mbox", MAIL)
    assert convert(source, root, "--report", "--json", "--mbox-timeout", "30", "--mbox-workers", "3") == 0
    assert batches == [3] and report_options(root)["workers"] == 3
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["summary"] == {"processed": 3, "written": 3, "skipped": 0, "errors": 0}
    assert "workers" not in envelope  # The stdout schema is unchanged.


def test_resume_may_change_the_worker_count(tmp_path, mbox, batches, capsys):
    root = tmp_path / "out"
    flags = ("--mbox-resume", "--json", "--mbox-timeout", "30", "--mbox-workers")
    assert convert(mbox, root, *flags, "3") == 0
    assert json.loads(capsys.readouterr().out)["recovery_counts"]["new"] == 3
    assert convert(mbox, root, *flags, "1") == 0
    assert json.loads(capsys.readouterr().out)["recovery_counts"]["reused"] == 3
    assert batches == [3]


# The real CLI, with workers that only its own cleanup can stop in time.
_CLI = textwrap.dedent("""
    import signal, sys
    from dead_letter.backend import cli
    from dead_letter.core import mbox_isolation
    signal.signal(signal.SIGINT, signal.default_int_handler)  # A background shell job inherits it ignored.
    program = "import os, sys, time; open(os.path.join(sys.argv[1], str(os.getpid())), 'w').close(); time.sleep(20)"
    mbox_isolation._worker_command = lambda request, *args: [sys.executable, "-I", "-S", "-c", program, sys.argv[1]]
    raise SystemExit(cli.main(sys.argv[2:]))
""")


@pytest.mark.skipif(os.name != "posix", reason="POSIX signal handling")
@pytest.mark.parametrize("signum, status", [(signal.SIGINT, 130), (signal.SIGTERM, -signal.SIGTERM)])
def test_signal_stops_every_parallel_worker(tmp_path, mbox, signum, status):
    pids, temporary, root = tmp_path / "pids", tmp_path / "tmp", tmp_path / "out"
    pids.mkdir()
    temporary.mkdir()
    process = subprocess.Popen(
        [sys.executable, "-c", _CLI, str(pids), "convert", str(mbox), "--output", str(root),
         "--json", "--mbox-timeout", "60", "--mbox-workers", "3"],
        env={**os.environ, "TMPDIR": str(temporary)}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        deadline = time.monotonic() + 20
        while len(list(pids.iterdir())) < 3:
            assert process.poll() is None and time.monotonic() < deadline, "workers did not start together"
            time.sleep(0.02)
        process.send_signal(signum)
        started = time.monotonic()
        out, err = process.communicate(timeout=15)
        assert time.monotonic() - started < 10
    finally:
        process.kill()
        process.wait()
    assert process.returncode == status, err
    assert json.loads(out)["status"] == "interrupted"
    for path in pids.iterdir():
        with pytest.raises(ProcessLookupError):
            os.kill(int(path.name), 0)  # Killed and reaped by the importer.
    assert not list(temporary.iterdir()) and not root.exists()
