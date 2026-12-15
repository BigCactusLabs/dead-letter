"""SIGTERM/SIGHUP to the CLI clean up a timed MBOX import like Ctrl-C (#378)."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from dead_letter.backend import mbox_cli
from dead_letter.core.types import ConvertOptions

# Skip before any POSIX-only name is looked up (Windows has no SIGHUP).
if os.name != "posix" or not hasattr(signal, "SIGHUP"):
    pytest.skip("POSIX termination signals", allow_module_level=True)

MBOX = b"From sender@example.test Thu Jun 11 00:38:38 2020\nSubject: hello\n\nBody\n"
TERMINATION = ["SIGTERM", "SIGHUP"]

# Runs the real CLI with a stand-in worker that records its pid. "sleep" then
# sleeps without any self-limit, so only the CLI's own cleanup can stop it in
# time; "real" waits a second and then becomes the real worker.
_CLI = textwrap.dedent("""
    import signal, sys
    from dead_letter.backend import cli
    from dead_letter.core import mbox_isolation
    pid_file, mode, hup = sys.argv[1:4]
    if hup == "ignore":
        signal.signal(signal.SIGHUP, signal.SIG_IGN)  # as nohup(1) leaves it
    program = "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); "
    if mode == "sleep":
        program += "time.sleep(10)"
    else:
        program += ("time.sleep(1); os.execv(sys.executable, "
                    "[sys.executable, '-I', '-m', 'dead_letter._mbox_worker', sys.argv[2]])")
    mbox_isolation._worker_command = lambda request, *args: [
        sys.executable, "-c", program, pid_file, str(request)]
    raise SystemExit(cli.main(sys.argv[4:]))
""")


def pid_is_live(pid):
    """True when pid exists and is not an exited zombie (a container's PID 1 may not reap)."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        if Path("/proc").is_dir():
            return False
    except OSError:
        pass
    else:
        fields = text.rsplit(")", 1)[-1].split()
        return bool(fields) and fields[0] not in {"Z", "X", "x"}
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def alive(pid, seconds=3.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not pid_is_live(pid):
            return False
        time.sleep(0.05)
    return True


def kill_session_leader(pid):
    # The stand-in worker leads its own session; a recycled pid almost never does.
    try:
        if pid_is_live(pid) and os.getpgid(pid) == pid:
            os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def wait_for_pid(path, process, seconds=10.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        assert process.poll() is None, "CLI exited before the worker started"
        try:
            return int(path.read_text())
        except (OSError, ValueError):
            time.sleep(0.02)
    raise AssertionError("worker never started")


class Run:
    def __init__(self, tmp_path, *, mode="sleep", hup="default", stderr=subprocess.PIPE):
        self.temporary = tmp_path / "tmp"
        self.temporary.mkdir()
        source = tmp_path / "mail.mbox"
        source.write_bytes(MBOX)
        self.output = tmp_path / "out"
        self.pid_file = tmp_path / "worker.pid"
        self.cli = subprocess.Popen(
            [sys.executable, "-c", _CLI, str(self.pid_file), mode, hup, "convert", str(source),
             "--output", str(self.output), "--report", "--mbox-timeout", "30"],
            env={**os.environ, "TMPDIR": str(self.temporary)}, stderr=stderr, text=True,
        )
        self.pid = None

    def worker_started(self):
        self.pid = wait_for_pid(self.pid_file, self.cli)
        return self.pid

    def close(self):
        if self.cli.poll() is None:
            self.cli.kill()
            self.cli.wait()
        if self.cli.stderr is not None and not self.cli.stderr.closed:
            self.cli.stderr.close()
        if self.pid is not None:
            kill_session_leader(self.pid)


@pytest.fixture
def run(tmp_path):
    runs = []
    def start(**kwargs):
        runs.append(Run(tmp_path, **kwargs))
        return runs[-1]
    yield start
    for item in runs:
        item.close()


@pytest.mark.parametrize("name", TERMINATION)
def test_termination_signal_reaps_worker_removes_temporaries_and_reports(run, name):
    signum = getattr(signal, name)
    job = run()
    pid = job.worker_started()
    job.cli.send_signal(signum)
    _, err = job.cli.communicate(timeout=10)
    # Cleanup ran first, then the signal's default action ended the CLI.
    assert job.cli.returncode == -signum
    assert not alive(pid), "worker outlived the terminated CLI"
    assert list(job.temporary.iterdir()) == []
    assert "Traceback" not in err
    assert "(interrupted)" in err
    report = json.loads((job.output / ".dead-letter-report.json").read_text(encoding="utf-8"))
    assert report["job"]["status"] == "interrupted"


@pytest.mark.parametrize("name", TERMINATION)
def test_closed_stderr_still_ends_with_the_signal(run, name):
    signum = getattr(signal, name)
    job = run()
    pid = job.worker_started()
    job.cli.stderr.close()  # The supervisor stops reading before it signals.
    job.cli.send_signal(signum)
    job.cli.wait(timeout=10)
    assert job.cli.returncode == -signum
    assert not alive(pid), "worker outlived the terminated CLI"
    assert list(job.temporary.iterdir()) == []


def test_ignored_sighup_stays_ignored(run):
    job = run(mode="real", hup="ignore")
    job.worker_started()
    job.cli.send_signal(signal.SIGHUP)
    _, err = job.cli.communicate(timeout=30)
    assert job.cli.returncode == 0, err
    assert len(list(job.output.glob("*.md"))) == 1
    assert list(job.temporary.iterdir()) == []


def test_caller_handlers_stay_installed_and_default_ones_are_routed(tmp_path, monkeypatch):
    import threading
    if threading.current_thread() is not threading.main_thread():
        pytest.skip("signal handlers can only change in the main thread")
    seen = []
    def convert(source, **kwargs):
        seen.append((signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP)))
        yield from ()
    monkeypatch.setattr(mbox_cli, "convert_mbox", convert)
    source = tmp_path / "mail.mbox"
    source.write_bytes(MBOX)

    def handler(signum, frame):
        pass

    previous = {signal.SIGTERM: signal.getsignal(signal.SIGTERM), signal.SIGHUP: signal.getsignal(signal.SIGHUP)}
    try:
        signal.signal(signal.SIGTERM, handler)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        assert mbox_cli.run_mbox(source, output=str(tmp_path / "a"), options=ConvertOptions()) == 0
        assert seen == [(handler, signal.SIG_IGN)]
        assert signal.getsignal(signal.SIGTERM) is handler
        assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN

        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGHUP, signal.SIG_DFL)
        assert mbox_cli.run_mbox(source, output=str(tmp_path / "b"), options=ConvertOptions()) == 0
        assert all(callable(installed) for installed in seen[1])
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
        assert signal.getsignal(signal.SIGHUP) is signal.SIG_DFL
    finally:
        for signum, installed in previous.items():
            signal.signal(signum, installed if installed is not None else signal.SIG_DFL)
