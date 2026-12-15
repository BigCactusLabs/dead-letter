"""SIGTERM/SIGHUP to the CLI clean up a timed MBOX import like Ctrl-C (#378)."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
import time

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX termination signals")

MBOX = b"From sender@example.test Thu Jun 11 00:38:38 2020\nSubject: hello\n\nBody\n"

# Runs the real CLI with a stand-in worker that records its pid and then sleeps
# without any self-limit, so only the CLI's own cleanup can stop it in time.
_CLI = textwrap.dedent("""
    import sys
    from dead_letter.backend import cli
    from dead_letter.core import mbox_isolation
    program = "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(10)"
    mbox_isolation._worker_command = lambda request, *args: [sys.executable, "-c", program, sys.argv[1]]
    raise SystemExit(cli.main(sys.argv[2:]))
""")


def wait_for_pid(path, process, seconds=10.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        assert process.poll() is None, "CLI exited before the worker started"
        try:
            return int(path.read_text())
        except (OSError, ValueError):
            time.sleep(0.02)
    raise AssertionError("worker never started")


def alive(pid, seconds=3.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        time.sleep(0.05)
    return True


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_termination_signal_reaps_worker_removes_temporaries_and_reports(tmp_path, signum):
    temporary = tmp_path / "tmp"
    temporary.mkdir()
    source = tmp_path / "mail.mbox"
    source.write_bytes(MBOX)
    output = tmp_path / "out"
    pid_file = tmp_path / "worker.pid"
    cli = subprocess.Popen(
        [sys.executable, "-c", _CLI, str(pid_file), "convert", str(source), "--output", str(output),
         "--report", "--mbox-timeout", "30"],
        env={**os.environ, "TMPDIR": str(temporary)}, stderr=subprocess.PIPE, text=True,
    )
    pid = None
    try:
        pid = wait_for_pid(pid_file, cli)
        cli.send_signal(signum)
        _, err = cli.communicate(timeout=10)
        # Cleanup ran first, then the signal's default action ended the CLI.
        assert cli.returncode == -signum
        assert not alive(pid), "worker outlived the terminated CLI"
        pid = None
        assert list(temporary.iterdir()) == []
        assert "Traceback" not in err
        assert "(interrupted)" in err
        report = json.loads((output / ".dead-letter-report.json").read_text(encoding="utf-8"))
        assert report["job"]["status"] == "interrupted"
    finally:
        if cli.poll() is None:
            cli.kill()
            cli.wait()
        if pid is not None:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
