"""A POSIX timed worker stops on its own deadline or when its parent dies (#378)."""
from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from dead_letter import _mbox_worker as worker
from dead_letter.core import mbox_isolation as isolation
from dead_letter.core.mbox import MboxRecord
from dead_letter.core.types import ConvertOptions

# Skip before any POSIX-only name is looked up (Windows has no SIGALRM/mkfifo).
if os.name != "posix" or not hasattr(os, "mkfifo") or not all(
    hasattr(signal, name) for name in ("SIGALRM", "setitimer", "pthread_sigmask")
):
    pytest.skip("POSIX worker lifetime; Windows uses its job object", allow_module_level=True)

MESSAGE = b"Subject: lifetime\n\nBody\n"


def blocking_request(tmp_path):
    # Opening a FIFO with no writer blocks in native code with the GIL released,
    # so the worker hangs exactly where a stuck read would.
    request = tmp_path / "request.json"
    os.mkfifo(request)
    return request


def launch_worker(request, lifetime):
    return subprocess.Popen(
        isolation._worker_command(request),
        env={**os.environ, worker.LIFETIME_ENV: lifetime}, stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    )


def stop(process):
    if process.poll() is None:
        process.kill()
    process.wait()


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


def gone(pid, seconds=10.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not pid_is_live(pid):
            return True
        time.sleep(0.05)
    return False


def kill_session_leader(pid):
    # The worker leads its own session; a recycled pid almost never does.
    try:
        if pid_is_live(pid) and os.getpgid(pid) == pid:
            os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def test_worker_ends_itself_at_its_own_deadline(tmp_path):
    process = launch_worker(blocking_request(tmp_path), "0.5")
    try:
        # The parent's pipe stays open: only the worker's own timer can stop it.
        assert process.wait(timeout=10) == -signal.SIGALRM
    finally:
        stop(process)
        process.stdin.close()


def test_worker_unblocks_an_inherited_sigalrm(tmp_path):
    # The signal mask survives exec: a launching thread that blocks SIGALRM
    # must not disable the worker's own deadline.
    request = blocking_request(tmp_path)
    launched = {}

    def launch():
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
        launched["process"] = launch_worker(request, "0.5")

    thread = threading.Thread(target=launch)
    thread.start()
    thread.join()
    process = launched["process"]
    try:
        assert process.wait(timeout=5) == -signal.SIGALRM
    except subprocess.TimeoutExpired:
        pytest.fail("worker with an inherited blocked SIGALRM outlived its deadline")
    finally:
        stop(process)
        process.stdin.close()


def test_worker_exits_when_the_parent_end_of_its_stdin_closes(tmp_path):
    process = launch_worker(blocking_request(tmp_path), "60")
    try:
        process.stdin.close()
        assert process.wait(timeout=10) == 1
    finally:
        stop(process)


@pytest.mark.parametrize("lifetime", ["0", "-1", "nan", "inf", "soon"])
def test_invalid_worker_lifetime_refuses_to_run(tmp_path, lifetime):
    process = launch_worker(tmp_path / "missing.json", lifetime)
    try:
        assert process.wait(timeout=10) == 2
    finally:
        stop(process)
        process.stdin.close()


_PARENT = textwrap.dedent("""
    import subprocess, sys
    from pathlib import Path
    from dead_letter.core import mbox_isolation as isolation
    real = subprocess.Popen
    def spawn(*args, **kwargs):
        process = real(*args, **kwargs)
        Path(sys.argv[2]).write_text(str(process.pid))
        return process
    isolation.subprocess.Popen = spawn
    isolation._run_worker(Path(sys.argv[1]), 60)
""")


def test_worker_stops_after_its_parent_is_killed(tmp_path):
    pid_file = tmp_path / "worker.pid"
    parent = subprocess.Popen([sys.executable, "-c", _PARENT, str(blocking_request(tmp_path)), str(pid_file)])
    try:
        deadline = time.monotonic() + 10
        while not pid_file.exists() or not pid_file.read_text():
            assert time.monotonic() < deadline and parent.poll() is None, "worker never started"
            time.sleep(0.02)
        pid = int(pid_file.read_text())
        parent.kill()  # SIGKILL: no cleanup runs in the parent.
        parent.wait()
        stopped = gone(pid)
        if not stopped:
            kill_session_leader(pid)
        assert stopped, "worker outlived its killed parent"
    finally:
        stop(parent)


def record_at(tmp_path):
    path = tmp_path / "input.eml"
    path.write_bytes(MESSAGE)
    return MboxRecord(1, 0, 0, len(MESSAGE), hashlib.sha256(MESSAGE).hexdigest(), path)


def convert(tmp_path, timeout=15):
    return isolation.convert_record_isolated(
        record_at(tmp_path), Path("archive.mbox"), tmp_path / "out", ConvertOptions(),
        bundles=False, unescape="preserve", timeout=timeout,
    )


def test_worker_gets_a_deadline_beyond_the_parent_timeout_and_a_parent_held_pipe(tmp_path, monkeypatch):
    probe = tmp_path / "probe.json"
    program = textwrap.dedent(f"""
        import json, os, stat
        json.dump({{"lifetime": os.environ.get({worker.LIFETIME_ENV!r}),
                   "pipe": stat.S_ISFIFO(os.fstat(0).st_mode)}}, open({str(probe)!r}, "w"))
    """)
    monkeypatch.setattr(isolation, "_worker_command", lambda request, *args: [sys.executable, "-I", "-c", program])
    convert(tmp_path, timeout=7.5)
    seen = json.loads(probe.read_text())
    assert float(seen["lifetime"]) == 7.5 + isolation._WORKER_DEADLINE_MARGIN
    assert seen["pipe"] is True


def test_worker_self_deadline_is_reported_as_a_timeout(tmp_path, monkeypatch):
    program = "import os, signal; os.kill(os.getpid(), signal.SIGALRM)"
    monkeypatch.setattr(isolation, "_worker_command", lambda request, *args: [sys.executable, "-I", "-c", program])
    result = convert(tmp_path)
    assert result.error["code"] == "mbox_message_timeout"
    assert result.output is None
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("mode", ["parent_exit", "deadline"])
def test_worker_arms_its_lifetime_before_a_slow_package_import(tmp_path, mode):
    # A timeout-only worker launches as a script so its deadline and parent
    # watch are armed before importing dead_letter or its parsers (#383).
    launch = isolation._worker_command(Path("request.json"))
    assert launch[1:3] == ["-I", "-B"]
    script = launch[3]
    stalled = tmp_path / "stalled"
    hook = textwrap.dedent("""
        import importlib.abc, runpy, sys, time
        from pathlib import Path
        script, marker = sys.argv[1], Path(sys.argv[2])
        class Slow(importlib.abc.MetaPathFinder):
            def find_spec(self, name, path=None, target=None):
                if name == "dead_letter":
                    sys.meta_path.remove(self)
                    marker.write_text("stalled", encoding="utf-8")
                    time.sleep(8)
                return None
        sys.meta_path.insert(0, Slow())
        sys.argv = [script, "request.json"]
        runpy.run_path(script, run_name="__main__")
    """)
    lifetime = "20.0" if mode == "parent_exit" else "0.5"
    process = subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", hook, script, str(stalled)],
        env={**os.environ, worker.LIFETIME_ENV: lifetime},
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 5
        while not stalled.exists():
            assert time.monotonic() < deadline and process.poll() is None, (
                "worker did not reach the stalled package import"
            )
            time.sleep(0.02)
        started = time.monotonic()
        if mode == "parent_exit":
            process.stdin.close()
            assert process.wait(timeout=5) == 1
        else:
            assert process.wait(timeout=5) == -signal.SIGALRM
        assert time.monotonic() - started < 3
    finally:
        stop(process)
        if process.stdin is not None and not process.stdin.closed:
            process.stdin.close()


_PARENT_WITH_FORK = textwrap.dedent("""
    import os, sys, time
    from pathlib import Path
    from dead_letter.core import mbox_isolation as isolation

    work = Path(sys.argv[1])
    WORKER = (
        "import os, time\\n"
        "from dead_letter._mbox_worker import _bound_lifetime\\n"
        "_bound_lifetime()\\n"
        f"tmp = {str(work / 'worker.pid.tmp')!r}\\n"
        f"dst = {str(work / 'worker.pid')!r}\\n"
        "with open(tmp, 'w', encoding='utf-8') as out:\\n"
        "    out.write(str(os.getpid()))\\n"
        "os.replace(tmp, dst)\\n"
        "time.sleep(120)\\n"
    )
    isolation._worker_command = lambda request, *budget: [sys.executable, "-I", "-c", WORKER]
    forked = []

    def cancel_requested():
        if not forked and (work / "worker.pid").exists():
            pid = os.fork()
            if pid == 0:  # a long-lived helper that inherits the pipe write end
                time.sleep(60)
                os._exit(0)
            forked.append(pid)
            tmp = work / "child.pid.tmp"
            tmp.write_text(str(pid), encoding="utf-8")
            os.replace(tmp, work / "child.pid")
        return False

    request = work / "request.json"
    request.write_text("{}", encoding="utf-8")
    isolation._run_worker(request, 20.0, cancel_requested=cancel_requested)
""")


def test_worker_stops_when_a_forked_helper_keeps_the_parent_pipe_open(tmp_path):
    # A forked helper inherits the parent's pipe write end, so EOF never
    # arrives; the parent-pid watch must still stop the worker (#383).
    host_script = tmp_path / "host.py"
    host_script.write_text(_PARENT_WITH_FORK, encoding="utf-8")
    host = subprocess.Popen([sys.executable, str(host_script), str(tmp_path)])
    worker_pid = child_pid = None
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if (tmp_path / "worker.pid").exists() and (tmp_path / "child.pid").exists():
                break
            assert host.poll() is None, (
                "host exited before the worker and helper started"
            )
            time.sleep(0.02)
        else:
            pytest.fail("worker and helper did not start")
        worker_pid = int((tmp_path / "worker.pid").read_text(encoding="utf-8"))
        child_pid = int((tmp_path / "child.pid").read_text(encoding="utf-8"))
        host.kill()
        host.wait()
        stopped = gone(worker_pid, seconds=5)
        if not stopped:
            kill_session_leader(worker_pid)
        assert stopped, "worker outlived the host while a forked helper held the pipe"
    finally:
        stop(host)
        if worker_pid is None and (tmp_path / "worker.pid").exists():
            worker_pid = int((tmp_path / "worker.pid").read_text(encoding="utf-8"))
        if child_pid is None and (tmp_path / "child.pid").exists():
            child_pid = int((tmp_path / "child.pid").read_text(encoding="utf-8"))
        if worker_pid is not None and pid_is_live(worker_pid):
            kill_session_leader(worker_pid)
        if child_pid is not None and pid_is_live(child_pid):
            try:
                os.kill(child_pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
