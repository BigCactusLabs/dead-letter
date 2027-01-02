"""Opt-in parallel MBOX workers: same results as one worker, in the same order."""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from contextlib import closing
from email.message import EmailMessage
from pathlib import Path

import pytest

from dead_letter.core import mbox as framing
from dead_letter.core import mbox_archive, mbox_import, mbox_resume
from dead_letter.core import mbox_isolation as isolation
from dead_letter.core.mbox import MboxCancelled, MboxFormatError, MboxLimits
from dead_letter.core.mbox_archive import convert_mbox_archive
from dead_letter.core.mbox_import import convert_mbox
from dead_letter.core.types import ConvertOptions, ThreadMode

POSTMARK = b"From sender@example.test Thu Jun 11 00:38:38 2020\n"
TIMEOUT = 60

# A test-only program in place of the private command builder. Its behavior is
# chosen per record by the test, never by mail. Every wait is bounded, so that a
# supervisor that fails to kill it cannot hang the suite.
_FAKE_WORKER = r'''
import json, os, sys, time
from pathlib import Path
request, modes, sync = Path(sys.argv[1]), json.loads(sys.argv[2]), Path(sys.argv[3])
data = json.loads(request.read_text(encoding="utf-8"))
record = data["record"]
mode = modes.get(str(record["index"]), "ok")
stem = f"{record['index']:08d}-{record['sha256'][:16]}"
def wait_for(count):
    end = time.monotonic() + 20
    while len(list(sync.iterdir())) < count:
        if time.monotonic() > end:
            os._exit(9)
        time.sleep(0.01)
(sync / str(record["index"])).touch()
if mode == "crash":
    os._exit(7)
if mode == "hang":
    time.sleep(30)
    os._exit(8)
if mode.startswith("together-"):
    wait_for(int(mode.rpartition("-")[2]))
if mode == "slow":
    time.sleep(0.5)
staged = Path(record["path"]).read_bytes()
artifacts = request.parent / "artifacts"
artifacts.mkdir()
if data["bundles"]:
    (artifacts / stem).mkdir()
    (artifacts / stem / "message.md").write_text(f"message {record['index']}\n", encoding="utf-8")
    (artifacts / stem / "source.eml").write_bytes(staged)
else:
    (artifacts / f"{stem}.md").write_bytes(staged)
(request.parent / "receipt.json").write_text("{" if mode == "bad-receipt" else json.dumps({
    "schema_version": 1, "index": record["index"], "sha256": record["sha256"],
    "success": True, "diagnostics": {"state": "normal"}, "error_code": None,
}), encoding="utf-8")
'''


def message(index: int) -> bytes:
    return f"From: sender@example.test\nSubject: Synthetic {index}\n\nBody {index}\n\n".encode()


def mailbox(tmp_path: Path, count: int = 4, **replaced: bytes) -> Path:
    """``count`` small messages; ``m2=b""`` replaces the second one."""
    path = tmp_path / "source.mbox"
    path.write_bytes(b"".join(POSTMARK + replaced.get(f"m{n}", message(n)) for n in range(1, count + 1)))
    return path


class Fakes:
    """Fast real subprocesses, plus a record of every process and batch."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.modes: dict[str, str] = {}
        self.sync = tmp_path / "sync"
        self.sync.mkdir()
        self.processes: list[subprocess.Popen[bytes]] = []
        self.batches: list[list[int]] = []
        popen, batch = subprocess.Popen, isolation._run_worker_batch

        def command(request: Path, *_budgets: str) -> list[str]:
            return [sys.executable, "-I", "-S", "-c", _FAKE_WORKER, str(request), json.dumps(self.modes), str(self.sync)]

        def spawn(*args, **kwargs):
            process = popen(*args, **kwargs)
            self.processes.append(process)
            return process

        def recorded(jobs, **kwargs):
            self.batches.append([job.record.index for job in jobs])
            return batch(jobs, **kwargs)

        monkeypatch.setattr(isolation, "_worker_command", command)
        monkeypatch.setattr(isolation.subprocess, "Popen", spawn)
        monkeypatch.setattr(isolation, "_run_worker_batch", recorded)

    def assert_idle(self) -> None:
        assert all(process.returncode is not None for process in self.processes), "a worker was not reaped"
        assert not [t.name for t in threading.enumerate() if t.name.startswith("dead-letter-worker")]

    def wait_started(self, count: int) -> None:
        end = time.monotonic() + 20
        while len(list(self.sync.iterdir())) < count:
            assert time.monotonic() < end, "workers did not start"
            time.sleep(0.01)


@pytest.fixture
def scratch(tmp_path, monkeypatch) -> Path:
    """Private temporary directory; anything left in it afterwards is a leak."""
    path = tmp_path / "scratch"
    path.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(path))
    return path


@pytest.fixture
def fakes(tmp_path, monkeypatch, scratch) -> Fakes:
    return Fakes(tmp_path, monkeypatch)


def rows(results, root: Path) -> list[tuple]:
    return [(
        row.source, None if row.output is None else row.output.relative_to(root.resolve()).as_posix(),
        row.success, row.mbox, row.diagnostics, row.error, row.recovery,
    ) for row in results]


def tree(root: Path) -> dict[str, bytes]:
    """Published files, without the private resume state."""
    return {
        p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*"))
        if p.is_file() and ".dead-letter-resume" not in p.parts
    }


def run(source: Path, root: Path, workers, **kwargs) -> list[tuple]:
    return rows(convert_mbox(source, output=root, timeout_seconds=TIMEOUT, workers=workers, **kwargs), root)


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------


@pytest.mark.parametrize("value, mode, expected", [
    (1, False, 1), (1, True, 1), (2, True, 2), (32, True, 32),
])
def test_worker_count_accepts_the_documented_values(value, mode, expected):
    assert isolation.resolve_workers(value, worker_mode=mode) == expected


@pytest.mark.parametrize("cpus, expected", [(None, 1), (1, 1), (3, 3), (64, 4)])
def test_auto_is_bounded_by_cpus_and_four(monkeypatch, cpus, expected):
    monkeypatch.setattr(isolation.os, "cpu_count", lambda: cpus)
    assert isolation.resolve_workers("auto", worker_mode=True) == expected
    with pytest.raises(ValueError, match="require worker mode"):
        isolation.resolve_workers("auto", worker_mode=False)


@pytest.mark.parametrize("mode", [False, True])
@pytest.mark.parametrize("value", [None, 0, -1, 33, True, False, 2.0, "2", "AUTO", "", [], 10**30])
def test_worker_count_rejects_everything_else(value, mode):
    with pytest.raises(ValueError, match=r"must be an integer between 1 and 32, or 'auto'"):
        isolation.resolve_workers(value, worker_mode=mode)


@pytest.mark.parametrize("workers, timeout, match", [
    (2, None, "require worker mode"), ("auto", None, "require worker mode"), (33, 30, "between 1 and 32"),
])
@pytest.mark.parametrize("extra", [{}, {"resume": True}])
def test_invalid_workers_are_rejected_before_staging_or_output(
    tmp_path, scratch, monkeypatch, workers, timeout, match, extra,
):
    monkeypatch.setattr(isolation.os, "cpu_count", lambda: 1)
    source = mailbox(tmp_path)
    archive = tmp_path / "takeout.zip"
    with zipfile.ZipFile(archive, "w") as out:
        out.writestr("mail.mbox", source.read_bytes())

    def unexpected(*_args, **_kwargs):
        pytest.fail("rejected settings must not stage anything")

    monkeypatch.setattr(mbox_archive, "TemporaryDirectory", unexpected)
    monkeypatch.setattr(framing, "TemporaryDirectory", unexpected)
    for convert, path in ((convert_mbox, source), (convert_mbox_archive, archive)):
        with pytest.raises(ValueError, match=match):
            next(convert(path, output=tmp_path / "out", workers=workers, timeout_seconds=timeout, **extra))
    assert not (tmp_path / "out").exists() and not list(scratch.iterdir())


# --------------------------------------------------------------------------
# Parity with one worker
# --------------------------------------------------------------------------


@pytest.mark.parametrize("bundles, dry_run", [(False, False), (True, False), (False, True)])
def test_real_parallel_workers_match_one_worker(tmp_path, scratch, bundles, dry_run):
    source = tmp_path / "archive.mbox"
    original = (Path(__file__).parent / "fixtures" / "takeout-synthetic.mbox").read_bytes()
    source.write_bytes(original)
    options = ConvertOptions(dry_run=dry_run, thread_mode=ThreadMode.STRUCTURED)
    serial, parallel = tmp_path / "serial", tmp_path / "parallel"
    expected = run(source, serial, 1, options=options, bundles=bundles)
    assert run(source, parallel, 3, options=options, bundles=bundles) == expected
    assert len(expected) > 1 and any(row[2] for row in expected)
    if dry_run:
        assert not serial.exists() and not parallel.exists()
    else:
        assert tree(parallel) == tree(serial)
    assert source.read_bytes() == original and not list(scratch.iterdir())


@pytest.mark.parametrize("resume", [False, True])
def test_one_worker_keeps_the_serial_path_on_the_calling_thread(tmp_path, fakes, monkeypatch, resume):
    real, threads = isolation._run_worker, []
    monkeypatch.setattr(isolation, "_run_worker", lambda *a, **k: threads.append(threading.get_ident()) or real(*a, **k))
    source = mailbox(tmp_path, 3)
    assert all(row[2] for row in run(source, tmp_path / "out", 1, resume=resume))
    assert threads == [threading.get_ident()] * 3 and fakes.batches == []


@pytest.mark.parametrize("bundles", [False, True])
@pytest.mark.parametrize("resume", [False, True])
def test_workers_overlap_but_never_across_a_yield(tmp_path, fakes, scratch, bundles, resume):
    # Each worker waits until its whole batch has started: one at a time would fail.
    fakes.modes = {"1": "together-3", "2": "together-3", "3": "together-3", "4": "together-5", "5": "together-5"}
    source = mailbox(tmp_path, 6)
    root = tmp_path / "out"
    seen = []
    with closing(convert_mbox(
        source, output=root, timeout_seconds=TIMEOUT, workers=3, bundles=bundles, resume=resume,
    )) as results:
        for row in results:
            fakes.assert_idle()
            assert row.success, row.error
            seen.append(row.mbox["index"])
            # Nothing of a later record is visible yet, and staged mail is gone.
            assert len([p for p in root.iterdir() if p.name != ".dead-letter-resume"]) == len(seen)
            assert not list(scratch.rglob("message-*.eml"))
    assert seen == [1, 2, 3, 4, 5, 6]
    assert fakes.batches == [[1, 2, 3], [4, 5, 6]]
    assert len({process.pid for process in fakes.processes}) == 6  # Never reused.
    assert not list(scratch.iterdir())


def test_tail_batch_of_one_runs_without_a_thread(tmp_path, fakes, scratch, monkeypatch):
    real, threads = isolation._run_worker, {}

    def tracked(request, *args, **kwargs):
        index = json.loads(request.read_text(encoding="utf-8"))["record"]["index"]
        threads[index] = threading.get_ident()
        return real(request, *args, **kwargs)

    monkeypatch.setattr(isolation, "_run_worker", tracked)
    assert all(row[2] for row in run(mailbox(tmp_path, 3), tmp_path / "out", 2))
    assert fakes.batches == [[1, 2], [3]]
    main = threading.get_ident()
    assert threads[1] != main and threads[2] != main and threads[3] == main
    assert not list(scratch.iterdir())


@pytest.mark.parametrize("cap, batches", [(2, [[1, 2], [3, 4], [5]]), (0, [[1], [2], [3], [4], [5]])])
@pytest.mark.parametrize("resume", [False, True])
def test_batch_bytes_are_capped_but_one_record_always_runs(
    tmp_path, fakes, scratch, monkeypatch, cap, batches, resume,
):
    monkeypatch.setattr(isolation, "DEFAULT_MAX_INFLIGHT_BYTES", cap * len(message(1)) or 1)
    real, staged = isolation._run_worker_batch, []

    def counted(jobs, **kwargs):
        staged.append(len(list(scratch.rglob("message-*.eml"))))
        return real(jobs, **kwargs)

    monkeypatch.setattr(isolation, "_run_worker_batch", counted)
    got = run(mailbox(tmp_path, 5), tmp_path / "out", 4, resume=resume)
    assert [row[3]["index"] for row in got] == [1, 2, 3, 4, 5] and all(row[2] for row in got)
    assert fakes.batches == batches
    # At most one more staged message than running workers: the held one.
    assert all(count <= len(batch) + 1 for count, batch in zip(staged, batches, strict=True))


def test_held_record_is_removed_when_the_caller_stops(tmp_path, fakes, scratch, monkeypatch):
    monkeypatch.setattr(isolation, "DEFAULT_MAX_INFLIGHT_BYTES", 1)
    with closing(convert_mbox(mailbox(tmp_path), output=tmp_path / "out", timeout_seconds=TIMEOUT, workers=4)) as results:
        assert next(results).success
        assert [p.name for p in scratch.rglob("message-*.eml")] == ["message-00000002.eml"]
    assert not list(scratch.iterdir()) and fakes.batches == [[1]]


@pytest.mark.parametrize("resume", [False, True])
def test_many_rejected_records_are_bounded_and_ordered(tmp_path, fakes, resume):
    empty = {f"m{n}": b"" for n in (*range(1, 4), *range(5, 40))}
    source = mailbox(tmp_path, 41, **empty)
    expected = run(source, tmp_path / "serial", 1, resume=resume)
    assert run(source, tmp_path / "parallel", 2, resume=resume) == expected
    assert [row[5]["code"] for row in expected if not row[2]] == ["mbox_empty_message"] * 38
    # Record 4 does not wait for 40: only 16 records may queue.
    assert fakes.batches == [[4], [40, 41]]


# --------------------------------------------------------------------------
# Early exit
# --------------------------------------------------------------------------


@pytest.mark.parametrize("bundles", [False, True])
def test_stopping_early_publishes_only_what_was_yielded(tmp_path, fakes, scratch, bundles):
    root = tmp_path / "out"
    with closing(convert_mbox(
        mailbox(tmp_path), output=root, timeout_seconds=TIMEOUT, workers=4, bundles=bundles,
    )) as results:
        first = next(results)
        assert fakes.batches == [[1, 2, 3, 4]]
    assert [p.name for p in root.iterdir()] == [first.output.parent.name if bundles else first.output.name]
    fakes.assert_idle()
    assert not list(scratch.iterdir())


@pytest.mark.parametrize("bundles", [False, True])
@pytest.mark.parametrize("rerun_workers", [1, 4])
def test_stopping_early_with_resume_retries_the_rest(tmp_path, fakes, scratch, bundles, rerun_workers):
    source, root = mailbox(tmp_path), tmp_path / "out"
    with closing(convert_mbox(
        source, output=root, timeout_seconds=TIMEOUT, workers=4, bundles=bundles, resume=True,
    )) as results:
        assert next(results).recovery == {"status": "new", "attempt": 1}
    assert len(tree(root)) == (2 if bundles else 1)
    with closing(sqlite3.connect(root / ".dead-letter-resume" / "journal.sqlite3")) as db:
        assert db.execute("SELECT id, phase, attempt FROM records ORDER BY id").fetchall() == [
            (1, "complete", 1), (2, "started", 1), (3, "started", 1), (4, "started", 1),
        ]
    again = run(source, root, rerun_workers, bundles=bundles, resume=True)
    assert [row[6] for row in again] == [{"status": "reused", "attempt": 1}] + [{"status": "retried", "attempt": 2}] * 3
    baseline = tmp_path / "baseline"
    run(source, baseline, 1, bundles=bundles)
    assert tree(root) == tree(baseline)
    assert not list(scratch.iterdir())


# --------------------------------------------------------------------------
# Failures
# --------------------------------------------------------------------------


def _inject(monkeypatch, outcomes, *, hurried=None):
    """Make ``_run_worker`` raise for chosen records; ``hurried`` gets a short timeout."""
    real = isolation._run_worker

    def injected(request, timeout, budget_args=(), **kwargs):
        index = json.loads(request.read_text(encoding="utf-8"))["record"]["index"]
        if index in outcomes:
            raise outcomes[index]
        return real(request, 0.5 if index == hurried else timeout, budget_args, **kwargs)

    monkeypatch.setattr(isolation, "_run_worker", injected)


@pytest.mark.parametrize("resume", [False, True])
def test_one_bad_record_never_affects_its_siblings(tmp_path, fakes, scratch, monkeypatch, resume):
    fakes.modes = {"2": "crash", "3": "hang", "4": "bad-receipt"}
    _inject(monkeypatch, {6: isolation._WorkerResourceLimit("cpu")}, hurried=3)
    source = mailbox(tmp_path, 7, m5=b"")
    root = tmp_path / "parallel"
    got = run(source, root, 7, resume=resume)
    assert [(row[5] or {}).get("code") for row in got] == [
        None, "mbox_worker_crashed", "mbox_message_timeout", "mbox_worker_invalid_result",
        "mbox_empty_message", "mbox_message_resource_limit", None,
    ]
    assert fakes.batches == [[1, 2, 3, 4, 6, 7]]
    assert [name[:8] for name in tree(root)] == ["00000001", "00000007"]
    fakes.assert_idle()
    assert not list(scratch.iterdir())
    assert got == run(source, tmp_path / "serial", 1, resume=resume)


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("bundles", [False, True])
def test_publication_failure_is_one_record(tmp_path, fakes, scratch, monkeypatch, resume, bundles):
    real = isolation._publish

    def broken(staged, root, **kwargs):
        if staged.name.startswith("00000002"):
            raise OSError("PRIVATE ERROR")
        return real(staged, root, **kwargs)

    monkeypatch.setattr(isolation, "_publish", broken)
    got = run(mailbox(tmp_path, 3), tmp_path / "out", 3, resume=resume, bundles=bundles)
    assert [(row[5] or {}).get("code") for row in got] == [None, "mbox_publish_failed", None]
    assert got[1][4] is None and "PRIVATE" not in str(got[1][5])
    assert not list(scratch.iterdir())


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("error", [
    isolation.MboxBudgetError("mbox_budget_apply_failed", "synthetic"), OSError("worker cannot start"),
])
def test_fatal_worker_error_drains_earlier_and_discards_later_records(
    tmp_path, fakes, scratch, monkeypatch, resume, error,
):
    # 1 is still running when 2 fails, and 3 never ends by itself.
    fakes.modes = {"1": "slow", "3": "hang"}
    _inject(monkeypatch, {2: error})
    source, root = mailbox(tmp_path), tmp_path / "parallel"
    started = time.monotonic()
    got = run(source, root, 4, resume=resume)
    assert time.monotonic() - started < 15, "later workers were waited for instead of stopped"
    assert [row[2] for row in got] == [True, False] and got[1][3] is None
    assert [name[:8] for name in tree(root)] == ["00000001"]
    fakes.assert_idle()
    assert not list(scratch.iterdir())
    serial = run(source, tmp_path / "serial", 1, resume=resume)
    assert got == serial


def test_launch_failure_of_a_real_process_is_archive_fatal(tmp_path, fakes, scratch, monkeypatch):
    spawn = isolation.subprocess.Popen

    def unavailable(command, *args, **kwargs):
        if json.loads(Path(command[5]).read_text(encoding="utf-8"))["record"]["index"] >= 2:
            raise OSError("worker cannot start")
        return spawn(command, *args, **kwargs)

    monkeypatch.setattr(isolation.subprocess, "Popen", unavailable)
    got = run(mailbox(tmp_path), tmp_path / "out", 4)
    assert [row[2] for row in got] == [True, False]
    assert got[1][3] is None and got[1][5]["code"] == "mbox_archive_error"
    assert not list(scratch.iterdir())


def test_supervisor_thread_that_cannot_start_is_archive_fatal(tmp_path, fakes, scratch, monkeypatch):
    start = threading.Thread.start

    def limited(self):
        if self.name == "dead-letter-worker-3":
            raise RuntimeError("can't start new thread")
        start(self)

    monkeypatch.setattr(threading.Thread, "start", limited)
    got = run(mailbox(tmp_path), tmp_path / "out", 4)
    assert [row[2] for row in got] == [True, True, False]
    assert got[2][3] is None and "supervisor" in got[2][5]["message"]
    fakes.assert_idle()
    assert len(fakes.processes) == 2 and not list(scratch.iterdir())


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("bad_at", [1, 2, 4, 6])
def test_framing_error_waits_for_queued_records(tmp_path, fakes, scratch, resume, bad_at):
    source = mailbox(tmp_path, 6, **{f"m{bad_at}": b"Subject: x\nContent-Length: 4\n\nBody\n\n"})
    got = run(source, tmp_path / "parallel", 4, resume=resume)
    assert [row[2] for row in got] == [True] * (bad_at - 1) + [False]
    assert got[-1][3] is None and got[-1][5]["code"] == "mbox_archive_error"
    assert got == run(source, tmp_path / "serial", 1, resume=resume)
    assert not list(scratch.iterdir())


# --------------------------------------------------------------------------
# Cancellation and Ctrl-C
# --------------------------------------------------------------------------


@pytest.mark.parametrize("resume", [False, True])
def test_cancellation_stops_every_worker(tmp_path, fakes, scratch, resume):
    fakes.modes = {"2": "hang", "3": "hang", "4": "hang"}
    source, root = mailbox(tmp_path), tmp_path / "out"
    before = source.read_bytes()
    with closing(convert_mbox(
        source, output=root, timeout_seconds=TIMEOUT, workers=4, resume=resume,
        cancel_requested=lambda: len(list(fakes.sync.iterdir())) == 4,
    )) as results:
        started = time.monotonic()
        with pytest.raises(MboxCancelled):
            next(results)
        assert time.monotonic() - started < 15
        fakes.assert_idle()
    assert sum(process.returncode != 0 for process in fakes.processes) >= 3  # Killed, not finished.
    assert not root.exists() or not tree(root)
    assert not list(scratch.iterdir()) and source.read_bytes() == before
    if resume:
        fakes.modes = {}
        assert [row[6] for row in run(source, root, 2, resume=True)] == [{"status": "retried", "attempt": 2}] * 4


@pytest.mark.parametrize("resume", [False, True])
def test_cancellation_between_publications_keeps_yielded_results(tmp_path, fakes, scratch, monkeypatch, resume):
    cancelled, real = threading.Event(), isolation._publish

    def publish_then_cancel(staged, root, **kwargs):
        # Once publication starts, that record is still finished and yielded.
        if staged.name.startswith("00000002"):
            cancelled.set()
        return real(staged, root, **kwargs)

    monkeypatch.setattr(isolation, "_publish", publish_then_cancel)
    root = tmp_path / "out"
    with closing(convert_mbox(
        mailbox(tmp_path), output=root, timeout_seconds=TIMEOUT, workers=4, resume=resume,
        cancel_requested=cancelled.is_set,
    )) as results:
        assert [next(results).mbox["index"], next(results).mbox["index"]] == [1, 2]
        with pytest.raises(MboxCancelled):
            next(results)
    assert [name[:8] for name in tree(root)] == ["00000001", "00000002"]
    assert not list(scratch.iterdir())


def test_cancellation_while_framing_discards_the_queued_batch(tmp_path, fakes, scratch):
    source = mailbox(tmp_path)
    with closing(convert_mbox(
        source, output=tmp_path / "out", timeout_seconds=TIMEOUT, workers=4,
        cancel_requested=lambda: len(list(scratch.rglob("message-*.eml"))) >= 3,
    )) as results, pytest.raises(MboxCancelled):
        next(results)
    assert fakes.batches == [] and not (tmp_path / "out").exists() and not list(scratch.iterdir())


@pytest.mark.skipif(os.name != "posix", reason="POSIX signal handling")
@pytest.mark.parametrize("interrupts", [1, 3])
def test_ctrl_c_stops_and_reaps_every_worker(tmp_path, fakes, scratch, interrupts):
    fakes.modes = {str(n): "hang" for n in range(1, 5)}

    def press() -> None:
        fakes.wait_started(4)
        for _ in range(interrupts):
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(0.02)

    def interrupt(signum, frame):
        # A late repeat must not escape into pytest after the import ended.
        if not done:
            signal.default_int_handler(signum, frame)

    done: list[bool] = []
    previous = signal.signal(signal.SIGINT, interrupt)
    presser = threading.Thread(target=press)
    try:
        with closing(convert_mbox(
            mailbox(tmp_path), output=tmp_path / "out", timeout_seconds=TIMEOUT, workers=4,
        )) as results:
            presser.start()
            started = time.monotonic()
            with pytest.raises(KeyboardInterrupt):
                next(results)
            done.append(True)
            assert time.monotonic() - started < 25
        presser.join()
    finally:
        done.append(True)
        signal.signal(signal.SIGINT, previous)
    fakes.assert_idle()
    assert [process.returncode for process in fakes.processes] == [-signal.SIGKILL] * 4
    assert not (tmp_path / "out").exists()
    # Every supervisor removes its own workspace, however often Ctrl-C is pressed.
    assert not list(scratch.glob("dead-letter-worker-*"))
    if interrupts == 1:
        assert not list(scratch.iterdir())


# --------------------------------------------------------------------------
# Resume
# --------------------------------------------------------------------------


@pytest.mark.parametrize("bundles", [False, True])
@pytest.mark.parametrize("first, second", [(1, 4), (4, 1)])
def test_worker_count_may_change_between_resumed_runs(tmp_path, fakes, bundles, first, second):
    source, root, baseline = mailbox(tmp_path, 5), tmp_path / "out", tmp_path / "baseline"
    fresh = run(source, root, first, bundles=bundles, resume=True)
    ordinary = run(source, baseline, 1, bundles=bundles)
    assert [row[:6] for row in fresh] == [row[:6] for row in ordinary]
    assert [row[6] for row in fresh] == [{"status": "new", "attempt": 1}] * 5
    assert tree(root) == tree(baseline)
    launched = len(fakes.processes)
    again = run(source, root, second, bundles=bundles, resume=True)
    assert [row[:6] for row in again] == [row[:6] for row in fresh]
    assert [row[6] for row in again] == [{"status": "reused", "attempt": 1}] * 5
    assert len(fakes.processes) == launched and tree(root) == tree(baseline)


def remove(root: Path, *indexes: int) -> None:
    for index in indexes:
        [path] = root.glob(f"{index:08d}-*")
        if path.is_dir():
            for member in path.iterdir():
                member.unlink()
            path.rmdir()
        else:
            path.unlink()


@pytest.mark.parametrize("bundles", [False, True])
def test_reused_records_do_not_split_a_batch(tmp_path, fakes, scratch, bundles):
    source, root = mailbox(tmp_path, 8), tmp_path / "out"
    run(source, root, 4, bundles=bundles, resume=True)
    before = tree(root)
    remove(root, 2, 5, 6)
    fakes.batches.clear()
    got = run(source, root, 2, bundles=bundles, resume=True)
    assert [row[6]["status"] for row in got] == [
        "reused", "retried", "reused", "reused", "retried", "retried", "reused", "reused",
    ]
    assert fakes.batches == [[2, 5], [6]]
    assert tree(root) == before and not list(scratch.iterdir())


@pytest.mark.parametrize("bundles", [False, True])
def test_last_records_are_restaged_for_a_rerun(tmp_path, fakes, scratch, bundles):
    """The framer ends before these run, and must leave their files alone."""
    source, root = mailbox(tmp_path, 4), tmp_path / "out"
    run(source, root, 4, bundles=bundles, resume=True)
    before = tree(root)
    remove(root, 3, 4)
    got = run(source, root, 4, bundles=bundles, resume=True)
    assert [row[6]["status"] for row in got] == ["reused", "reused", "retried", "retried"], got
    assert tree(root) == before and not list(scratch.iterdir())


def unpublish(root: Path, index: int) -> None:
    """Put a completed flat record back to the moment before its publication."""
    [target] = root.glob(f"{index:08d}-*.md")
    stage = root / ".dead-letter-resume" / target.stem
    stage.mkdir(mode=0o700)
    target.rename(stage / target.name)
    with closing(sqlite3.connect(root / ".dead-letter-resume" / "journal.sqlite3")) as db, db:
        db.execute("UPDATE records SET phase='prepared' WHERE id=?", (index,))


def test_prepared_record_is_recovered_only_after_earlier_records(tmp_path, fakes, monkeypatch):
    source, root = mailbox(tmp_path, 6), tmp_path / "out"
    run(source, root, 4, resume=True)
    before = tree(root)
    remove(root, 1, 2, 5)
    unpublish(root, 3)
    link, published = os.link, []

    def recorded(src, dst, **kwargs):
        published.append(int(Path(dst).name[:8]))
        return link(src, dst, **kwargs)

    monkeypatch.setattr(mbox_resume.os, "link", recorded)
    fakes.batches.clear()
    got = run(source, root, 4, resume=True)
    assert [(row[6]["status"], row[6]["attempt"]) for row in got] == [
        ("retried", 2), ("retried", 2), ("recovered", 1), ("reused", 1), ("retried", 2), ("reused", 1),
    ]
    assert published == [1, 2, 3, 5] and fakes.batches == [[1, 2], [5]]
    assert tree(root) == before


@pytest.mark.parametrize("bundles", [False, True])
def test_modified_output_conflicts_after_queued_records(tmp_path, fakes, scratch, bundles):
    source = mailbox(tmp_path, 5)
    outcomes = {}
    for workers in (1, 4):
        root = tmp_path / f"out-{workers}"
        run(source, root, 1, bundles=bundles, resume=True)
        remove(root, 1, 2)
        [edited] = root.glob("00000003-*/message.md" if bundles else "00000003-*")
        edited.write_bytes(b"user edit")
        outcomes[workers] = run(source, root, workers, bundles=bundles, resume=True)
        assert edited.read_bytes() == b"user edit"
    assert outcomes[4] == outcomes[1]
    assert [(row[6] or {}).get("status") for row in outcomes[4]] == ["retried", "retried", None]
    assert outcomes[4][-1][5]["code"] == "mbox_resume_conflict"
    assert not list(scratch.iterdir())


def test_foreign_output_conflicts_after_queued_records(tmp_path, fakes, scratch):
    source = mailbox(tmp_path, 4)
    run(source, tmp_path / "names", 1)
    [name] = [path.name for path in (tmp_path / "names").glob("00000003-*")]
    outcomes = {}
    for workers in (1, 4):
        root = tmp_path / f"out-{workers}"
        root.mkdir()
        (root / name).write_text("foreign", encoding="utf-8")
        outcomes[workers] = run(source, root, workers, resume=True)
        assert (root / name).read_text(encoding="utf-8") == "foreign"
    assert outcomes[4] == outcomes[1] and [row[2] for row in outcomes[4]] == [True, True, False]
    assert outcomes[4][-1][5]["code"] == "mbox_resume_conflict"
    assert fakes.batches == [[1, 2]] and not list(scratch.iterdir())


def test_source_changed_before_a_late_restage_reports_after_queued_records(tmp_path, fakes, scratch, monkeypatch):
    """A queued rerun whose re-read no longer hashes the same keeps earlier results."""
    source, root = mailbox(tmp_path, 4), tmp_path / "out"
    run(source, root, 4, resume=True)
    remove(root, 1, 2, 3)
    real = framing._frame_mbox

    def tampered(*args, **kwargs):
        with closing(real(*args, **kwargs)) as frames:
            for record, materialize in frames:
                if record.index == 3:
                    def materialize():
                        raise MboxFormatError("MBOX changed during import; use an immutable export and rerun")
                yield record, materialize

    monkeypatch.setattr(framing, "_frame_mbox", tampered)
    got = run(source, root, 4, resume=True)
    assert [row[2] for row in got] == [True, True, False] and got[-1][5]["code"] == "mbox_archive_error"
    with closing(sqlite3.connect(root / ".dead-letter-resume" / "journal.sqlite3")) as db:
        assert db.execute("SELECT phase FROM records WHERE id=3").fetchone() == ("complete",)
    assert not list(scratch.iterdir())


def test_over_limit_bundle_fails_alone_and_is_not_reconverted(tmp_path, scratch, monkeypatch):
    monkeypatch.setattr(mbox_resume, "MAX_BUNDLE_FILES", 3)
    large = EmailMessage()
    large["From"] = "sender@example.test"
    large.set_content("Body\n")
    for index in range(3):
        large.add_attachment(b"data", maintype="application", subtype="octet-stream", filename=f"{index}.bin")
    large.set_boundary("synthetic")
    source = mailbox(tmp_path, 3, m2=large.as_bytes() + b"\n")
    outcomes = {}
    for workers in (1, 3):
        root = tmp_path / f"out-{workers}"
        outcomes[workers] = [run(source, root, workers, bundles=True, resume=True)]
        remove(root, 1, 3)
        outcomes[workers].append(run(source, root, workers, bundles=True, resume=True))
        assert len(list((root / ".dead-letter-resume").glob(".abandoned-*"))) == 1
    assert outcomes[3] == outcomes[1]
    for attempt, got in enumerate(outcomes[3], 1):
        assert [(row[5] or {}).get("code") for row in got] == [None, "mbox_resume_receipt_limit", None]
        assert [row[6]["attempt"] for row in got] == [attempt] * 3
    assert not list(scratch.iterdir())


def test_peek_is_read_only(tmp_path, fakes):
    source, root = mailbox(tmp_path, 3), tmp_path / "out"
    got = run(source, root, 1, resume=True)
    identities = [{k: v for k, v in row[3].items() if k != "unescape"} for row in got]
    unpublish(root, 2)
    remove(root, 3)
    database = root / ".dead-letter-resume" / "journal.sqlite3"
    with closing(sqlite3.connect(database)) as db:
        contract = json.loads(db.execute("SELECT contract FROM meta").fetchone()[0])
    assert not any("workers" in key for key in contract)
    contract.pop("bundles")

    lock_file = root / ".dead-letter-resume" / "lock"
    lock_before = lock_file.read_bytes()

    def state():
        # Skip the active lock file: Windows mandatory byte-range locking blocks
        # reading byte 0 through a second handle while the journal holds the lock.
        return {
            p.relative_to(root).as_posix(): p.read_bytes()
            for p in root.rglob("*")
            if p.is_file() and p != lock_file
        }

    with mbox_resume.ResumeJournal(root, contract) as journal:
        before = state()
        seen = journal.peek_reusable(identities[0])
        assert seen is not None and seen[2:] == ("reused", 1)
        assert seen[0] == root / got[0][1]
        assert [journal.peek_reusable(identity) for identity in identities[1:]] == [None, None]
        assert [journal.needs_recovery(identity) for identity in identities] == [True, True, False]
        (root / got[0][1]).write_bytes(b"user edit")
        with pytest.raises(mbox_resume.MboxResumeError, match="mbox_resume_conflict"):
            journal.peek_reusable(identities[0])
        (root / got[0][1]).write_bytes(before[got[0][1]])
        assert state() == before
    assert lock_file.read_bytes() == lock_before


# --------------------------------------------------------------------------
# Compressed archives, unique staging and Windows removal
# --------------------------------------------------------------------------


@pytest.mark.parametrize("resume", [False, True])
def test_archive_import_runs_parallel_workers(tmp_path, fakes, scratch, resume):
    source = tmp_path / "takeout.zip"
    with zipfile.ZipFile(source, "w") as out:
        out.writestr("Takeout/Mail/All mail.mbox", mailbox(tmp_path).read_bytes())

    def convert(root, workers):
        return rows(convert_mbox_archive(source, output=root, timeout_seconds=TIMEOUT, workers=workers, resume=resume), root)

    fakes.modes = {str(n): f"together-{2 if n < 3 else 4}" for n in range(1, 5)}
    got = convert(tmp_path / "parallel", 2)
    assert fakes.batches == [[1, 2], [3, 4]] and all(row[2] for row in got)
    fakes.modes = {}
    assert got == convert(tmp_path / "serial", 1)
    assert tree(tmp_path / "parallel") == tree(tmp_path / "serial")
    if resume:
        assert [row[6]["status"] for row in convert(tmp_path / "parallel", 1)] == ["reused"] * 4
    assert not list(scratch.iterdir())


@pytest.mark.parametrize("deferred", [False, True])
def test_unique_staging_keeps_one_closed_file_per_admitted_record(tmp_path, scratch, deferred):
    source, staging = mailbox(tmp_path, 4, m2=b"", m3=message(3) + b"x" * 400 + b"\n"), tmp_path / "staging"
    staging.mkdir()
    paths = []
    with closing(framing._frame_mbox(
        source, limits=MboxLimits(max_message_bytes=300), unique_staging=True, staging_dir=staging,
        defer=lambda _index: deferred,
    )) as frames:
        for record, materialize in frames:
            paths.append(materialize() if materialize else record.path)
    assert paths == [staging / "message-00000001.eml", None, None, staging / "message-00000004.eml"]
    # Still there after the framer ended, and nothing of a rejected record is.
    assert {p.name: p.read_bytes() for p in staging.iterdir()} == {
        "message-00000001.eml": message(1), "message-00000004.eml": message(4),
    }
    assert not list(scratch.iterdir())


def test_unique_staging_removes_a_partial_file(tmp_path):
    source, staging = mailbox(tmp_path, 2), tmp_path / "staging"
    staging.mkdir()
    source.write_bytes(source.read_bytes() + POSTMARK + b"Content-Length: 4\n\nBody\n\n")
    with closing(framing._frame_mbox(source, unique_staging=True, staging_dir=staging)) as frames:
        next(frames)
        next(frames)
        with pytest.raises(MboxFormatError):
            next(frames)
    assert sorted(p.name for p in staging.iterdir()) == ["message-00000001.eml", "message-00000002.eml"]


def test_unique_staging_removes_a_failed_restage(tmp_path):
    source, staging = mailbox(tmp_path, 2), tmp_path / "staging"
    staging.mkdir()
    saved = source.stat()
    with closing(framing._frame_mbox(
        source, unique_staging=True, staging_dir=staging, defer=lambda _index: True,
    )) as frames:
        _record, materialize = next(frames)
        source.write_bytes(source.read_bytes().replace(b"Body 1", b"Body X"))
        os.utime(source, ns=(saved.st_atime_ns, saved.st_mtime_ns))
        with pytest.raises(MboxFormatError):
            materialize()
    assert not list(staging.iterdir())


@pytest.mark.parametrize("platform, denials, removed", [("win32", 3, True), ("win32", 10**6, False), ("linux", 1, False)])
def test_staged_file_removal_waits_for_a_dying_windows_worker(tmp_path, monkeypatch, platform, denials, removed):
    path = tmp_path / "message-00000001.eml"
    path.touch()
    clock, attempts, unlink = iter(range(10**6)), [], Path.unlink

    def denied(self, missing_ok=False):
        attempts.append(self)
        if len(attempts) <= denials:
            raise PermissionError(32, "The process cannot access the file")
        unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", denied)
    monkeypatch.setattr(isolation, "monotonic", lambda: next(clock))  # One second per reading.
    monkeypatch.setattr(isolation, "sleep", lambda _: None)
    monkeypatch.setattr(isolation.sys, "platform", platform)
    if removed:
        isolation._unlink_staged(path)
        isolation._unlink_staged(path)  # Already gone.
        isolation._unlink_staged(None)
    else:
        with pytest.raises(PermissionError):
            isolation._unlink_staged(path)
        assert len(attempts) == (1 if platform == "linux" else 5)
    assert path.exists() is not removed


def test_import_module_still_has_no_eager_isolation_import():
    """Workers import mbox_import; parallel supervision must stay out of them."""
    code = "import sys, dead_letter.core.mbox_import; print('dead_letter.core.mbox_isolation' in sys.modules)"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=True)
    assert result.stdout.strip() == "False"
    assert mbox_import.convert_mbox is convert_mbox


# --------------------------------------------------------------------------
# Cross-family review regressions (W01-W08)
# --------------------------------------------------------------------------


@pytest.mark.skipif(os.name != "posix", reason="POSIX signal handling")
def test_ctrl_c_waits_for_every_supervisor_to_actually_finish(monkeypatch):
    """W01: an interrupt during Thread.join() never returns before all supervisors exit."""
    import _thread
    from types import SimpleNamespace

    done: list[int] = []

    def fake(job, **kwargs):
        time.sleep(0.25 if job.record.index == 1 else 0.05)
        done.append(job.record.index)
        return isolation._WorkerRunResult(job)

    monkeypatch.setattr(isolation, "_prepare_and_run_worker", fake)
    timer = threading.Timer(0.02, _thread.interrupt_main)
    timer.start()
    try:
        with pytest.raises(KeyboardInterrupt):
            isolation._run_worker_batch([SimpleNamespace(record=SimpleNamespace(index=i)) for i in (1, 2)])  # type: ignore[arg-type]
        assert sorted(done) == [1, 2]
    finally:
        timer.cancel()


@pytest.mark.parametrize("resume", [False, True])
def test_persistent_staged_unlink_failure_stops_admitting_new_batches(tmp_path, fakes, scratch, monkeypatch, resume):
    """W02: unresolved staged-file removal error stops new batches instead of leaking unbounded files."""
    attempts: list[Path | None] = []

    def stuck(path: Path | None) -> None:
        attempts.append(path)
        raise PermissionError(32, "The process cannot access the file")

    monkeypatch.setattr(isolation, "_unlink_staged", stuck)
    got = run(mailbox(tmp_path, 6), tmp_path / "out", 2, resume=resume)
    assert fakes.batches == [[1, 2]]
    assert len(attempts) == 2  # Both staged files in batch 1 were attempted.
    assert len(got) == 1 and got[0][2] is False and got[0][3] is None
    assert got[0][5]["code"] == ("mbox_resume_io_error" if resume else "mbox_archive_error")


def test_cancellation_during_prepared_recovery_still_yields_published_result(tmp_path, fakes, monkeypatch):
    """W03: once recover() publishes a prepared record, yield it before checking cancellation."""
    source, root = mailbox(tmp_path, 3), tmp_path / "out"
    run(source, root, 2, resume=True)
    unpublish(root, 1)
    cancelled = threading.Event()
    real_recover = mbox_resume.ResumeJournal.recover

    def recover_and_cancel(self, identity):
        recovered = real_recover(self, identity)
        if identity["index"] == 1:
            cancelled.set()
        return recovered

    monkeypatch.setattr(mbox_resume.ResumeJournal, "recover", recover_and_cancel)
    with closing(convert_mbox(
        source, output=root, timeout_seconds=TIMEOUT, workers=2, resume=True,
        cancel_requested=cancelled.is_set,
    )) as results:
        first = next(results)
        assert first.success and first.mbox["index"] == 1 and first.recovery == {"status": "recovered", "attempt": 1}
        with pytest.raises(MboxCancelled):
            next(results)


def test_source_mutation_detected_between_results_of_short_final_batch(tmp_path, fakes):
    """W04: appending to a 2-record archive after result 1 with workers=3 still reports mutation."""
    source, root = mailbox(tmp_path, 2), tmp_path / "out"
    with closing(convert_mbox(source, output=root, timeout_seconds=TIMEOUT, workers=3)) as results:
        first = next(results)
        assert first.success and first.mbox["index"] == 1
        with source.open("ab") as handle:
            handle.write(POSTMARK + message(3))
        second = next(results)
        assert not second.success and second.mbox is None
        assert second.error["code"] == "mbox_archive_error"
    assert [name[:8] for name in tree(root)] == ["00000001"]


def test_cancelled_parallel_batch_preserves_supervisor_cleanup_notes(monkeypatch):
    """W05: Windows job close/drain cleanup notes on cancelled supervisors propagate on MboxCancelled."""
    from types import SimpleNamespace

    started = threading.Barrier(2)

    def failing_cleanup(job, *, cancel_requested=None):
        started.wait(timeout=5)
        while not (cancel_requested and cancel_requested()):
            time.sleep(0.01)
        exc = MboxCancelled("MBOX import cancelled")
        exc.add_note(f"mbox_budget_apply_failed: job close failed for {job.record.index}")
        raise exc

    monkeypatch.setattr(isolation, "_prepare_and_run_worker", failing_cleanup)
    cancelled = threading.Event()
    threading.Timer(0.05, cancelled.set).start()
    with pytest.raises(MboxCancelled) as error:
        isolation._run_worker_batch(
            [SimpleNamespace(record=SimpleNamespace(index=i)) for i in (1, 2)],  # type: ignore[arg-type]
            cancel_requested=cancelled.is_set,
        )
    notes = getattr(error.value, "__notes__", [])
    assert any("job close failed for 1" in n for n in notes)
    assert any("job close failed for 2" in n for n in notes)


@pytest.mark.parametrize("resume", [False, True])
def test_early_close_surfaces_unpublished_workspace_cleanup_failure(tmp_path, fakes, monkeypatch, resume):
    """W06: persistent workspace removal failure on early close() is raised, never swallowed."""
    source, root = mailbox(tmp_path, 3), tmp_path / "out"
    real_prepare = isolation._prepare_and_run_worker
    attempted: list[int] = []

    def sticky_workspace(job, *, cancel_requested=None):
        res = real_prepare(job, cancel_requested=cancel_requested)
        if job.record.index > 1:
            def fail_cleanup(idx=job.record.index):
                attempted.append(idx)
                raise PermissionError(32, "workspace still locked")
            res.workspace.callback(fail_cleanup)
        return res

    monkeypatch.setattr(isolation, "_prepare_and_run_worker", sticky_workspace)
    with pytest.raises(RuntimeError, match="workspace could not be removed"):
        with closing(convert_mbox(source, output=root, timeout_seconds=TIMEOUT, workers=3, resume=resume)) as results:
            first = next(results)
            assert first.success and first.mbox["index"] == 1
    assert sorted(attempted) == [2, 3]


@pytest.mark.skipif(os.name != "posix", reason="POSIX signal handling")
def test_ctrl_c_during_workspace_cleanup_finishes_removal(tmp_path, monkeypatch):
    """W07: handled POSIX signals are deferred across TemporaryDirectory.cleanup()."""
    cleaned: list[bool] = []

    class SignalingDir:
        def __init__(self, **_kwargs):
            self.name = str(tmp_path)

        def cleanup(self) -> None:
            signal.raise_signal(signal.SIGINT)
            cleaned.append(True)

    monkeypatch.setattr(isolation, "TemporaryDirectory", SignalingDir)
    with pytest.raises(KeyboardInterrupt):
        with isolation._private_workspace():
            pass
    assert cleaned == [True]


def test_interrupt_immediately_after_thread_start_waits_for_supervisor(monkeypatch):
    """G2-01: KeyboardInterrupt right after Thread.start() still joins the started supervisor."""
    from types import SimpleNamespace

    done: list[int] = []

    def fake(job, **kwargs):
        time.sleep(0.08)
        done.append(job.record.index)
        return isolation._WorkerRunResult(job)

    real_start = threading.Thread.start
    raised = False

    def interrupting_start(self) -> None:
        nonlocal raised
        real_start(self)
        if not raised:
            raised = True
            raise KeyboardInterrupt

    monkeypatch.setattr(isolation, "_prepare_and_run_worker", fake)
    monkeypatch.setattr(threading.Thread, "start", interrupting_start)
    with pytest.raises(KeyboardInterrupt):
        isolation._run_worker_batch([SimpleNamespace(record=SimpleNamespace(index=i)) for i in (1, 2)])  # type: ignore[arg-type]
    assert done == [1]


@pytest.mark.parametrize("batch_size", [1, 2])
def test_worker_fatal_error_precedes_staged_unlink_error_and_stops_admission(tmp_path, monkeypatch, batch_size):
    """G2-02: archive-fatal run.error + notes survive a concurrent staged unlink failure."""
    from types import SimpleNamespace

    unlinked: list[Path] = []
    admitted: list[int] = []

    def fake_prepare(job, *, cancel_requested=None):
        if job.record.index == batch_size:
            exc = isolation.MboxBudgetError("mbox_budget_apply_failed", "worker could not apply budget")
            exc.add_note("mbox_budget_apply_failed: job close failed")
            raise exc
        return isolation._WorkerRunResult(job)

    def stuck_unlink(path: Path | None) -> None:
        assert path is not None
        unlinked.append(path)
        raise PermissionError(32, "staged file locked")

    monkeypatch.setattr(isolation, "_prepare_and_run_worker", fake_prepare)
    monkeypatch.setattr(isolation, "_unlink_staged", stuck_unlink)

    records = []
    for index in range(1, batch_size + 2):
        staged = tmp_path / f"message-{index:08d}.eml"
        staged.write_bytes(b"From: a@b.test\n\nBody\n")
        records.append((SimpleNamespace(index=index, path=staged, message_offset=0, end_offset=20), None))

    def plan(record, _materialize, _first, _fits):
        admitted.append(record.index)
        job = SimpleNamespace(record=record)
        return isolation._BatchItem(lambda _run: None, job)  # type: ignore[arg-type]

    with pytest.raises(isolation.MboxBudgetError) as error:
        list(isolation._convert_in_batches(iter(records), plan, workers=batch_size))  # type: ignore[arg-type]
    notes = getattr(error.value, "__notes__", [])
    assert any("job close failed" in note for note in notes)
    assert any("staged message file could not be removed" in note for note in notes)
    assert len(unlinked) == batch_size
    assert admitted == list(range(1, batch_size + 1))


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("inner_also_fails", [False, True])
def test_early_close_surfaces_outer_staging_cleanup_failure(
    tmp_path, fakes, monkeypatch, resume, inner_also_fails,
):
    """G2-03: outer dead-letter-mbox- cleanup failure on GeneratorExit never triggers ignored-GeneratorExit."""
    source, root = mailbox(tmp_path, 3), tmp_path / "out"
    real_tempdir = isolation.TemporaryDirectory
    real_prepare = isolation._prepare_and_run_worker

    class StickyStaging:
        def __init__(self, *args, **kwargs):
            self._inner = real_tempdir(*args, **kwargs)
            self.name = self._inner.name
            self._fail = kwargs.get("prefix") == "dead-letter-mbox-"

        def cleanup(self) -> None:
            self._inner.cleanup()
            if self._fail:
                raise PermissionError(32, "staging workspace locked")

    if inner_also_fails:
        def sticky_worker(job, *, cancel_requested=None):
            res = real_prepare(job, cancel_requested=cancel_requested)
            if job.record.index > 1:
                res.workspace.callback(lambda: (_ for _ in ()).throw(PermissionError(32, "worker locked")))
            return res

        monkeypatch.setattr(isolation, "_prepare_and_run_worker", sticky_worker)

    monkeypatch.setattr(isolation, "TemporaryDirectory", StickyStaging)
    with pytest.raises(RuntimeError) as error:
        with closing(convert_mbox(source, output=root, timeout_seconds=TIMEOUT, workers=3, resume=resume)) as results:
            first = next(results)
            assert first.success and first.mbox["index"] == 1
    message = str(error.value)
    assert "ignored GeneratorExit" not in message
    if inner_also_fails:
        assert "worker workspace could not be removed" in message
        assert any("staging workspace could not be removed" in note for note in getattr(error.value, "__notes__", []))
    else:
        assert "staging workspace could not be removed" in message
