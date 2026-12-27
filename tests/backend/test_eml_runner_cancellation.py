"""Cancelling an EML job's Task still ends the job in one honest terminal status (#382).

Conversion threads cannot be stopped once started, so a cancelled runner waits
for each, records its result, and only then seals and commits. After the seal
(#377) the report's status is final and a late cancellation cannot change it.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import threading
from collections.abc import Callable
from pathlib import Path

import pytest

import dead_letter.backend.jobs as jobs
from dead_letter.backend.jobs import TERMINAL_STATUSES, JobManager, ReservedDir
from dead_letter.backend.schemas import JobCreateRequest, JobOptions
from dead_letter.core.types import BundleResult


class _Conversions:
    """Stands in for ``run_bundle_conversion``; behaviour is chosen by file stem.

    A stem containing ``bad`` returns a failed result, ``raise`` raises, anything else moves its
    source into a bundle. A gated stem signals ``started`` and waits for
    ``release`` before doing its work, then signals ``finished``.
    """

    def __init__(self, *gated: str) -> None:
        self.started = {stem: threading.Event() for stem in gated}
        self.release = {stem: threading.Event() for stem in gated}
        self.finished = {stem: threading.Event() for stem in gated}
        self.calls: list[str] = []
        self._lock = threading.Lock()

    def release_all(self) -> None:
        for event in self.release.values():
            event.set()

    def __call__(self, path, *, bundle_root, options, source_handling):
        _ = (options, source_handling)
        src = Path(path)
        with self._lock:
            self.calls.append(src.name)
        try:
            if src.stem in self.release:
                self.started[src.stem].set()
                assert self.release[src.stem].wait(5), "conversion was never released"
            if "raise" in src.stem:
                raise RuntimeError(f"backend blew up on {src.name}")
            if "bad" in src.stem:
                return BundleResult(
                    source=src, bundle=None, markdown=None, source_artifact=None, attachments=[],
                    success=False, error="conversion failed", dry_run=False, error_code="conversion_failed",
                ), None
            bundle = Path(bundle_root) / src.stem
            bundle.mkdir(parents=True, exist_ok=True)
            markdown = bundle / "message.md"
            markdown.write_text("ok", encoding="utf-8")
            src.unlink()
            return BundleResult(
                source=src, bundle=bundle, markdown=markdown, source_artifact=bundle / src.name,
                attachments=[], success=True, error=None, dry_run=False,
            ), None
        finally:
            if src.stem in self.finished:
                self.finished[src.stem].set()


class _Writer:
    """Wraps ``_build_and_write_report``: optionally pauses, and can return None."""

    def __init__(self, *, pause: bool, returns_none: bool = False) -> None:
        self.pause = pause
        self.returns_none = returns_none
        self.reached = threading.Event()
        self.release = threading.Event()
        self.written = threading.Event()
        self.original = jobs._build_and_write_report

    def __call__(self, *args, **kwargs):
        self.reached.set()
        if self.pause:
            assert self.release.wait(5), "report writer was never released"
        try:
            return None if self.returns_none else self.original(*args, **kwargs)
        finally:
            self.written.set()


class _GatedLock(asyncio.Lock):
    """Holds back each acquire for which ``gate`` is true until ``opened`` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.gate: Callable[[], bool] = lambda: False
        self.reached = asyncio.Event()
        self.opened = asyncio.Event()

    async def acquire(self) -> bool:
        if self.gate():
            self.reached.set()
            await self.opened.wait()
        return await super().acquire()


@pytest.fixture
def rmdir_calls(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    calls: list[Path] = []
    original = Path.rmdir

    def spy(self: Path) -> None:
        calls.append(Path(self))
        original(self)

    monkeypatch.setattr(Path, "rmdir", spy)
    return calls


def _manager(tmp_path: Path, *, worker_count: int = 1) -> JobManager:
    (tmp_path / "Cabinet").mkdir(parents=True, exist_ok=True)
    return JobManager(worker_count=worker_count, inbox_root=tmp_path / "Inbox", cabinet_root=tmp_path / "Cabinet")


def _batch(tmp_path: Path, *stems: str) -> Path:
    batch = tmp_path / "Inbox" / "_batch-synthetic"
    batch.mkdir(parents=True)
    for stem in stems:
        (batch / f"{stem}.eml").write_text("x", encoding="utf-8")
    return batch


def _report(tmp_path: Path, job_id: str) -> dict:
    return json.loads((tmp_path / "Cabinet" / f".dead-letter-report-{job_id}.json").read_text(encoding="utf-8"))


async def _start(manager: JobManager, mode: str, path: Path, **options: bool):
    # A _batch() directory stands in for the one POST /api/import-batch reserves,
    # which the job owns and removes once empty.
    created = await manager.create_job(
        JobCreateRequest(mode=mode, input_path=str(path), options=JobOptions(**options)),
        reserved_dir=ReservedDir.capture(path, path.parent) if path.name.startswith("_batch-") else None,
    )
    # create_job does not yield after creating the Task, so it has not run yet.
    (task,) = manager._tasks
    record = manager._jobs[created.id]
    assert record.status == "queued" and not task.done()
    return created.id, task, record


async def _reached(event: threading.Event) -> None:
    assert await asyncio.to_thread(event.wait, 5), "thread checkpoint not reached"


async def _until(predicate: Callable[[], bool]) -> None:
    deadline = asyncio.get_running_loop().time() + 5
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "condition not reached"
        await asyncio.sleep(0)


async def _turns(count: int = 3) -> None:
    # Each turn runs every callback already scheduled, such as a delivered cancellation.
    for _ in range(count):
        await asyncio.sleep(0)


async def _finish(task: asyncio.Task[None]) -> None:
    done, _ = await asyncio.wait({task}, timeout=5)
    assert task in done, "job task did not finish"


# --- queued ---------------------------------------------------------------


@pytest.mark.anyio
async def test_task_cancelled_before_its_first_step_settles_job_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversions = _Conversions()
    monkeypatch.setattr(jobs, "run_bundle_conversion", conversions)
    manager = _manager(tmp_path)
    job_id, task, record = await _start(manager, "directory", _batch(tmp_path, "one"), report=True)

    task.cancel()
    await _finish(task)

    assert task.cancelled()
    assert record.status == "cancelled"
    assert record.finished_at is not None
    assert record.cancel_requested is True
    assert record.report_path is None
    assert conversions.calls == []
    assert not (tmp_path / "Cabinet" / f".dead-letter-report-{job_id}.json").exists()
    late = await manager.cancel_job(job_id)
    assert (late.status, late.accepted) == ("cancelled", False)


@pytest.mark.anyio
@pytest.mark.parametrize("cancels", [1, 2])
async def test_task_cancelled_during_initial_lock_wait_ends_cancelled_and_reraises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancels: int,
) -> None:
    conversions = _Conversions()
    monkeypatch.setattr(jobs, "run_bundle_conversion", conversions)
    manager = _manager(tmp_path)
    job_id, task, record = await _start(manager, "directory", _batch(tmp_path, "one"), report=True)

    await manager._lock.acquire()
    try:
        await _turns()  # the runner starts and waits for the lock
        for _ in range(cancels):
            task.cancel()
            await _turns()
        assert not task.done()
        assert record.status == "queued"
        assert record.cancel_requested is True
    finally:
        manager._lock.release()
    await _finish(task)

    assert task.cancelled()
    assert record.status == "cancelled"
    assert record.finished_at is not None
    assert record.report_path is None
    assert conversions.calls == []
    assert not (tmp_path / "Cabinet" / f".dead-letter-report-{job_id}.json").exists()


@pytest.mark.anyio
async def test_api_cancel_of_queued_job_is_immediate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conversions = _Conversions()
    monkeypatch.setattr(jobs, "run_bundle_conversion", conversions)
    manager = _manager(tmp_path)
    job_id, task, record = await _start(manager, "directory", _batch(tmp_path, "one"), report=True)

    response = await manager.cancel_job(job_id)

    assert (response.status, response.accepted) == ("cancelled", True)
    assert record.status == "cancelled"
    assert record.finished_at is not None
    assert record.cancel_requested is True
    await _finish(task)
    assert not task.cancelled() and task.exception() is None
    assert conversions.calls == []
    assert record.report_path is None


# --- running, before the seal -------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("cancels", [1, 2])
async def test_runner_cancel_waits_for_every_started_conversion_and_records_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rmdir_calls: list[Path], cancels: int,
) -> None:
    conversions = _Conversions("a", "b-raise")
    monkeypatch.setattr(jobs, "run_bundle_conversion", conversions)
    manager = _manager(tmp_path, worker_count=2)
    batch = _batch(tmp_path, "a", "b-raise", "c")
    job_id, task, record = await _start(manager, "directory", batch, report=True)
    try:
        await _reached(conversions.started["a"])
        await _reached(conversions.started["b-raise"])
        for _ in range(cancels):
            task.cancel()
            await _turns()

        # Both threads are still running: the job must not be terminal.
        assert not task.done()
        assert record.cancel_requested is True
        assert record.status == "running" and record.finished_at is None
        assert not record.eml_cancellation_sealed
        assert len(record.files) == 3

        conversions.release["a"].set()
        await _until(lambda: record.progress.completed == 1)
        await _turns()
        assert not task.done()
        assert record.status == "running" and record.finished_at is None
    finally:
        conversions.release_all()
    await _finish(task)

    assert task.cancelled()
    assert record.status == "cancelled"
    assert record.finished_at is not None
    assert record.cancel_requested is True
    # Both in-flight conversions are recorded; the third file never started.
    assert sorted(conversions.calls) == ["a.eml", "b-raise.eml"]
    assert (batch / "c.eml").exists()
    assert (record.progress.completed, record.progress.failed) == (1, 1)
    assert (record.summary.written, record.summary.errors) == (1, 1)
    assert [(error.code, Path(error.path).name) for error in record.errors] == [("backend_exception", "b-raise.eml")]
    report = _report(tmp_path, job_id)
    assert report["job"]["status"] == record.status == "cancelled"
    assert sorted((item["source"], item["success"]) for item in report["results"]) == [
        ("a.eml", True), ("b-raise.eml", False),
    ]
    assert record.report_path is not None and Path(record.report_path).is_file()
    assert batch in rmdir_calls


@pytest.mark.anyio
async def test_worker_failure_still_records_the_other_workers_started_conversion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversions = _Conversions("a", "b")
    monkeypatch.setattr(jobs, "run_bundle_conversion", conversions)
    original_resolve_files = JobManager._resolve_files

    class _ExplodingOnThird(list[Path]):
        def __iter__(self):
            for idx, item in enumerate(super().__iter__(), 1):
                if idx == 3:
                    raise ValueError("options exploded on third file")
                yield item

    def resolve_with_failure(request, *, cabinet_root: Path):
        return _ExplodingOnThird(original_resolve_files(request, cabinet_root=cabinet_root))

    # A failure outside the per-file conversion guard ends that worker: the job-failure path.
    monkeypatch.setattr(JobManager, "_resolve_files", staticmethod(resolve_with_failure))
    manager = _manager(tmp_path, worker_count=2)
    batch = _batch(tmp_path, "a", "b", "c", "d")
    job_id, task, record = await _start(manager, "directory", batch, report=True)
    try:
        await _reached(conversions.started["a"])
        await _reached(conversions.started["b"])
        conversions.release["a"].set()
        await _until(lambda: record.summary.written == 1)
        await _turns()
        assert not task.done()
        assert record.status == "running" and not record.eml_cancellation_sealed
    finally:
        conversions.release_all()
    await _finish(task)

    assert not task.cancelled() and task.exception() is None
    assert record.status == "completed_with_errors"
    assert record.cancel_requested is False
    assert [(error.code, error.message) for error in record.errors] == [
        ("job_failure", "options exploded on third file"),
    ]
    assert record.summary.written == 2
    assert sorted(conversions.calls) == ["a.eml", "b.eml"]
    assert (batch / "c.eml").exists()
    assert (batch / "d.eml").exists()
    report = _report(tmp_path, job_id)
    assert report["job"]["status"] == "completed_with_errors"
    assert sorted(item["source"] for item in report["results"]) == ["a.eml", "b.eml"]


@pytest.mark.anyio
async def test_report_source_formatting_error_falls_back_without_dropping_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversions = _Conversions()
    monkeypatch.setattr(jobs, "run_bundle_conversion", conversions)

    def broken_source(*_args, **_kwargs):
        raise ValueError("report source failed")

    monkeypatch.setattr(jobs, "report_source_for_path", broken_source)
    manager = _manager(tmp_path, worker_count=1)
    batch = _batch(tmp_path, "only")
    job_id, task, record = await _start(manager, "directory", batch, report=True)
    await _finish(task)

    assert record.status == "completed_with_errors"
    assert record.progress.completed == 1 and record.progress.failed == 0
    assert record.summary.written == 1 and record.summary.errors == 1
    assert [(e.code, e.message) for e in record.errors] == [("job_failure", "report source failed")]
    report = _report(tmp_path, job_id)
    assert [item["source"] for item in report["results"]] == ["only.eml"]


@pytest.mark.anyio
async def test_cancelling_every_job_task_while_a_worker_waits_to_record_keeps_its_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rmdir_calls: list[Path],
) -> None:
    conversions = _Conversions("one")
    monkeypatch.setattr(jobs, "run_bundle_conversion", conversions)
    manager = _manager(tmp_path)
    manager._lock = lock = _GatedLock()
    batch = _batch(tmp_path, "one", "two")
    before = asyncio.all_tasks()
    job_id, task, record = await _start(manager, "directory", batch, report=True)
    try:
        await _reached(conversions.started["one"])
        job_tasks = asyncio.all_tasks() - before
        assert task in job_tasks and len(job_tasks) == 2  # the runner and its one worker
        # The worker's next lock wait is the one that records the finished conversion.
        lock.gate = lambda: conversions.finished["one"].is_set() and asyncio.current_task() in job_tasks
        conversions.release["one"].set()
        await asyncio.wait_for(lock.reached.wait(), 5)
        # Loop shutdown cancels every Task, the workers included.
        for _ in range(2):
            for job_task in job_tasks:
                job_task.cancel()
            await _turns()
        assert not task.done()
        assert record.status == "running" and record.cancel_requested is True
        assert record.progress.completed == 0
    finally:
        lock.opened.set()
        conversions.release_all()
    await _finish(task)

    assert task.cancelled()
    assert record.status == "cancelled"
    assert record.progress.completed == 1 and record.summary.written == 1
    assert conversions.calls == ["one.eml"]
    assert (batch / "two.eml").exists()
    assert _report(tmp_path, job_id)["job"]["status"] == "cancelled"
    assert batch in rmdir_calls


# --- running, after the seal ------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["report_write", "report_write_twice", "final_lock"])
@pytest.mark.parametrize("writer_returns_none", [False, True])
async def test_runner_cancel_after_seal_keeps_sealed_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rmdir_calls: list[Path],
    phase: str,
    writer_returns_none: bool,
) -> None:
    """The #382 repro: a late Task cancel must not turn a sealed success into cancelled."""
    monkeypatch.setattr(jobs, "run_bundle_conversion", _Conversions())
    writer = _Writer(pause=phase != "final_lock", returns_none=writer_returns_none)
    monkeypatch.setattr(jobs, "_build_and_write_report", writer)
    manager = _manager(tmp_path)
    manager._lock = lock = _GatedLock()
    batch = _batch(tmp_path, "one")
    job_id, task, record = await _start(manager, "directory", batch, report=True)
    lock.gate = lambda: asyncio.current_task() is task and record.eml_cancellation_sealed
    try:
        if phase == "final_lock":
            await asyncio.wait_for(lock.reached.wait(), 5)
            assert writer.written.is_set()
        else:
            await _reached(writer.reached)
        assert record.eml_cancellation_sealed and record.status == "running"
        for _ in range(2 if phase == "report_write_twice" else 1):
            task.cancel()
            await _turns()
        assert not task.done()
        assert record.status == "running" and record.finished_at is None
        assert record.cancel_requested is False
    finally:
        writer.release.set()
        lock.opened.set()
    await _finish(task)

    assert task.cancelled()
    assert record.status == "succeeded"
    assert record.finished_at is not None
    assert record.cancel_requested is False
    if writer_returns_none:
        assert record.report_path is None
    else:
        assert record.report_path is not None
        assert _report(tmp_path, job_id)["job"]["status"] == record.status
    assert writer.written.is_set()
    assert batch in rmdir_calls and not batch.exists()
    late = await manager.cancel_job(job_id)
    assert (late.status, late.accepted) == ("succeeded", False)


@pytest.mark.anyio
async def test_api_cancel_before_seal_then_runner_cancel_during_report_ends_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rmdir_calls: list[Path],
) -> None:
    conversions = _Conversions("one")
    monkeypatch.setattr(jobs, "run_bundle_conversion", conversions)
    writer = _Writer(pause=True)
    monkeypatch.setattr(jobs, "_build_and_write_report", writer)
    manager = _manager(tmp_path)
    batch = _batch(tmp_path, "one")
    job_id, task, record = await _start(manager, "directory", batch, report=True)
    try:
        await _reached(conversions.started["one"])
        assert (await manager.cancel_job(job_id)).accepted
        conversions.release["one"].set()
        await _reached(writer.reached)
        task.cancel()
        await _turns()
        assert not task.done()
        assert record.status == "running" and record.eml_cancellation_sealed
    finally:
        conversions.release_all()
        writer.release.set()
    await _finish(task)

    assert task.cancelled()
    assert record.status == "cancelled"
    assert record.finished_at is not None
    assert record.cancel_requested is True
    assert record.report_path is not None
    assert _report(tmp_path, job_id)["job"]["status"] == "cancelled"
    assert record.summary.written == 1
    assert batch in rmdir_calls


@pytest.mark.anyio
@pytest.mark.parametrize("sealed", ["succeeded", "failed", "completed_with_errors", "cancelled"])
async def test_report_disabled_runner_cancel_during_final_lock_keeps_sealed_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rmdir_calls: list[Path], sealed: str,
) -> None:
    conversions = _Conversions("one")
    if sealed != "cancelled":
        conversions.release["one"].set()
    monkeypatch.setattr(jobs, "run_bundle_conversion", conversions)
    manager = _manager(tmp_path)
    manager._lock = lock = _GatedLock()
    if sealed == "failed":
        # Only a file-mode job fails as a whole.
        batch = _batch(tmp_path, "bad")
        mode, input_path = "file", batch / "bad.eml"
    else:
        batch = _batch(tmp_path, *(["one", "bad"] if sealed == "completed_with_errors" else ["one"]))
        mode, input_path = "directory", batch
    job_id, task, record = await _start(manager, mode, input_path)
    lock.gate = lambda: asyncio.current_task() is task and record.eml_cancellation_sealed
    try:
        if sealed == "cancelled":
            await _reached(conversions.started["one"])
            assert (await manager.cancel_job(job_id)).accepted
            conversions.release["one"].set()
        await asyncio.wait_for(lock.reached.wait(), 5)
        for _ in range(2):
            task.cancel()
            await _turns()
        assert not task.done()
        assert record.status == "running" and record.finished_at is None
    finally:
        lock.opened.set()
        conversions.release_all()
    await _finish(task)

    assert task.cancelled()
    assert record.status == sealed
    assert record.finished_at is not None
    assert record.cancel_requested is (sealed == "cancelled")
    assert record.report_path is None
    assert not (tmp_path / "Cabinet" / f".dead-letter-report-{job_id}.json").exists()
    if mode == "directory":
        assert batch in rmdir_calls
    else:
        assert rmdir_calls == []  # cleanup applies only to a reserved batch directory input


@pytest.mark.anyio
async def test_report_writer_exception_keeps_sealed_status_without_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rmdir_calls: list[Path], caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(jobs, "run_bundle_conversion", _Conversions())

    def crashing_writer(*_args, **_kwargs):
        raise RuntimeError("synthetic writer crash")

    monkeypatch.setattr(jobs, "_build_and_write_report", crashing_writer)
    caplog.set_level(logging.ERROR, logger="dead_letter.backend.jobs")
    manager = _manager(tmp_path)
    batch = _batch(tmp_path, "one")
    job_id, task, record = await _start(manager, "directory", batch, report=True)
    await _finish(task)

    assert not task.cancelled() and task.exception() is None
    assert record.status == "succeeded"
    assert record.finished_at is not None
    assert record.report_path is None
    assert "synthetic writer crash" in caplog.text
    assert batch in rmdir_calls and not batch.exists()


# --- loop shutdown ------------------------------------------------------------


@pytest.mark.parametrize("phase", ["conversion", "report"])
def test_asyncio_run_shutdown_commits_status_matching_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rmdir_calls: list[Path], phase: str,
) -> None:
    conversions = _Conversions("one") if phase == "conversion" else _Conversions()
    monkeypatch.setattr(jobs, "run_bundle_conversion", conversions)
    writer = _Writer(pause=phase == "report")
    monkeypatch.setattr(jobs, "_build_and_write_report", writer)
    batch = _batch(tmp_path, "one", "two")
    state: dict[str, object] = {}

    async def main() -> None:
        manager = _manager(tmp_path)
        job_id, task, record = await _start(manager, "directory", batch, report=True)
        state.update(job_id=job_id, task=task, record=record)
        checkpoint = conversions.started["one"] if phase == "conversion" else writer.reached
        await _reached(checkpoint)
        loop = asyncio.get_running_loop()

        def release_once_cancelled() -> None:
            # Unblock the thread only after asyncio.run has cancelled the job.
            if task.cancelling() or task.done():
                conversions.release_all()
                writer.release.set()
            else:
                loop.call_soon(release_once_cancelled)

        loop.call_soon(release_once_cancelled)
        # Returning now leaves the job mid-work for asyncio.run to cancel.

    try:
        asyncio.run(main())
    finally:
        conversions.release_all()
        writer.release.set()

    task, record = state["task"], state["record"]
    assert task.cancelled()
    expected = "cancelled" if phase == "conversion" else "succeeded"
    assert record.status in TERMINAL_STATUSES
    assert record.status == expected
    assert record.finished_at is not None
    assert record.cancel_requested is (phase == "conversion")
    assert writer.written.is_set()
    assert record.report_path is not None
    assert _report(tmp_path, state["job_id"])["job"]["status"] == record.status
    if phase == "conversion":
        # The started conversion was recorded; the next file never started.
        assert conversions.calls == ["one.eml"]
        assert record.summary.written == 1
        assert (batch / "two.eml").exists()
    else:
        assert record.summary.written == 2
    assert batch in rmdir_calls


@pytest.mark.parametrize(
    "raised", [concurrent.futures.CancelledError, asyncio.CancelledError], ids=["concurrent", "asyncio"],
)
def test_conversion_that_raises_cancelled_error_is_recorded_without_spinning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raised: type[BaseException],
) -> None:
    def cancelled_inside(path, **_kwargs):
        raise raised()

    monkeypatch.setattr(jobs, "run_bundle_conversion", cancelled_inside)
    real_shield = asyncio.shield
    shields = 0

    def counting_shield(awaitable):
        # Re-awaiting a future that holds CancelledError never yields to the
        # loop, so a regression would hang; fail the runner instead.
        nonlocal shields
        shields += 1
        if shields > 1000:
            raise AssertionError("runner kept re-awaiting a call that ended cancelled")
        return real_shield(awaitable)

    monkeypatch.setattr(asyncio, "shield", counting_shield)
    state: dict[str, object] = {}

    async def main() -> None:
        manager = _manager(tmp_path)
        _job_id, task, record = await _start(manager, "directory", _batch(tmp_path, "one"))
        await _finish(task)
        state.update(task=task, record=record)

    asyncio.run(main())

    task, record = state["task"], state["record"]
    assert shields <= 2
    assert not task.cancelled() and task.exception() is None
    assert record.status == "completed_with_errors"
    assert record.cancel_requested is False
    assert [error.code for error in record.errors] == ["backend_exception"]
    assert "ended cancelled" in record.errors[0].message


# --- settlement fallback --------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("exit_state", ["queued", "running", "running_cancelled"])
async def test_runner_that_exits_without_a_terminal_status_is_settled_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, exit_state: str,
) -> None:
    manager = _manager(tmp_path)

    async def broken_runner(job_id: str) -> None:
        if exit_state != "queued":
            async with manager._lock:
                manager._transition(manager._jobs[job_id], "running")
        if exit_state == "running_cancelled":
            raise asyncio.CancelledError
        raise RuntimeError("synthetic runner crash")

    monkeypatch.setattr(manager, "_run_job", broken_runner)
    caplog.set_level(logging.ERROR, logger="dead_letter.backend.jobs")
    job_id, task, record = await _start(manager, "directory", _batch(tmp_path, "one"))
    await _finish(task)
    await _until(lambda: record.status in TERMINAL_STATUSES)

    assert record.status == "failed"
    assert record.started_at is not None and record.finished_at is not None
    assert record.cancel_requested is False
    assert [error.code for error in record.errors] == ["job_failure"]
    assert record.summary.errors == 1
    if exit_state == "running_cancelled":
        assert task.cancelled()
    else:
        assert record.errors[0].message == "synthetic runner crash"
        assert "Background job" in caplog.text and "synthetic runner crash" in caplog.text
    assert (await manager.get_job(job_id)).status == "failed"


# --- cross-family review regressions (F1, F2, F4, F5, F6, F7) ------------------


@pytest.mark.anyio
async def test_queued_executor_conversion_skips_if_cancelled_before_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F1: a conversion still waiting in a 1-thread executor queue must not touch its file after cancel."""
    conversions = _Conversions("a")
    monkeypatch.setattr(jobs, "run_bundle_conversion", conversions)
    loop = asyncio.get_running_loop()
    single = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    original_run = loop.run_in_executor

    def run_on_single(_executor, *args):
        return original_run(single, *args)

    monkeypatch.setattr(loop, "run_in_executor", run_on_single)
    manager = _manager(tmp_path, worker_count=2)
    batch = _batch(tmp_path, "a", "b")
    try:
        job_id, task, record = await _start(manager, "directory", batch, report=True)
        try:
            await _until(lambda: conversions.started["a"].is_set())
            await _turns()
            cancel_resp = await manager.cancel_job(job_id)
            assert cancel_resp is not None and cancel_resp.accepted is True
        finally:
            conversions.release_all()
        await _finish(task)
    finally:
        single.shutdown(wait=True)

    assert record.status == "cancelled"
    assert conversions.calls == ["a.eml"]
    assert record.progress.completed == 1 and record.summary.written == 1
    assert (batch / "b.eml").exists()


@pytest.mark.anyio
async def test_worker_creation_failure_drains_already_created_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F2: if creating worker 2 raises, worker 1 must finish and record before terminal status."""
    conversions = _Conversions("a")
    monkeypatch.setattr(jobs, "run_bundle_conversion", conversions)
    original_create_task = asyncio.create_task
    worker_creates = 0

    def fail_second_worker(coro, *args, **kwargs):
        nonlocal worker_creates
        if getattr(coro, "__qualname__", "").endswith(".worker"):
            worker_creates += 1
            if worker_creates == 2:
                coro.close()
                raise RuntimeError("task factory failed")
        return original_create_task(coro, *args, **kwargs)

    monkeypatch.setattr(asyncio, "create_task", fail_second_worker)
    manager = _manager(tmp_path, worker_count=2)
    batch = _batch(tmp_path, "a", "b")
    job_id, task, record = await _start(manager, "directory", batch, report=True)
    try:
        # Give worker 1 a chance to start before releasing, or release once started.
        await _turns()
        if conversions.started["a"].is_set():
            assert record.status == "running"
    finally:
        conversions.release_all()
    await _finish(task)

    assert record.status in {"completed_with_errors", "failed"}
    assert record.finished_at is not None
    assert any(err.code == "job_failure" and "task factory failed" in err.message for err in record.errors)
    # No post-terminal mutation: completed equals written and matches converter calls.
    assert record.progress.completed == len(conversions.calls)


@pytest.mark.anyio
async def test_base_exception_in_report_writer_still_commits_sealed_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F4: a non-Exception BaseException in report publication still commits the sealed status."""
    class _CustomBase(BaseException):
        pass

    conversions = _Conversions()
    monkeypatch.setattr(jobs, "run_bundle_conversion", conversions)
    original_writer = jobs._build_and_write_report

    def write_then_boom(*args, **kwargs):
        original_writer(*args, **kwargs)
        raise _CustomBase("post-write base exception")

    monkeypatch.setattr(jobs, "_build_and_write_report", write_then_boom)
    manager = _manager(tmp_path, worker_count=1)
    batch = _batch(tmp_path, "a")
    job_id, task, record = await _start(manager, "directory", batch, report=True)
    await _finish(task)

    assert isinstance(task.exception(), _CustomBase)
    assert record.status == "succeeded"
    assert record.finished_at is not None
    assert _report(tmp_path, job_id)["job"]["status"] == "succeeded"


@pytest.mark.anyio
async def test_worker_cancelled_before_first_step_cancels_job_not_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F5: cancelling a worker before its first step must end the job cancelled, not succeeded."""
    conversions = _Conversions()
    monkeypatch.setattr(jobs, "run_bundle_conversion", conversions)
    original_create_task = asyncio.create_task

    def cancel_worker_immediately(coro, *args, **kwargs):
        created = original_create_task(coro, *args, **kwargs)
        if getattr(coro, "__qualname__", "").endswith(".worker"):
            created.cancel()
        return created

    monkeypatch.setattr(asyncio, "create_task", cancel_worker_immediately)
    manager = _manager(tmp_path, worker_count=1)
    batch = _batch(tmp_path, "a")
    _job_id, task, record = await _start(manager, "directory", batch, report=True)
    await _finish(task)

    assert record.status == "cancelled"
    assert record.cancel_requested is True
    assert conversions.calls == []
    assert (batch / "a.eml").exists()


@pytest.mark.anyio
async def test_converter_base_exception_keeps_item_identity_and_stops_siblings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F6: GeneratorExit from converter records per-file error and stops sibling admission."""
    conversions = _Conversions("b")
    a_started = threading.Event()
    a_release = threading.Event()

    def convert_with_gen_exit(path, **kwargs):
        if Path(path).stem == "a":
            a_started.set()
            assert a_release.wait(5)
            raise GeneratorExit("converter generator exit")
        return conversions(path, **kwargs)

    monkeypatch.setattr(jobs, "run_bundle_conversion", convert_with_gen_exit)
    manager = _manager(tmp_path, worker_count=2)
    batch = _batch(tmp_path, "a", "b", "c")
    job_id, task, record = await _start(manager, "directory", batch, report=True)
    try:
        await _reached(a_started)
        await _reached(conversions.started["b"])
        a_release.set()
        await _until(lambda: len(record.errors) >= 1)
    finally:
        a_release.set()
        conversions.release_all()
    await _finish(task)

    assert record.status == "completed_with_errors"
    assert any(err.code == "backend_exception" and err.path and err.path.endswith("a.eml") for err in record.errors)
    assert (batch / "c.eml").exists()
    report = _report(tmp_path, job_id)
    assert sorted(item["source"] for item in report["results"]) == ["a.eml", "b.eml"]


@pytest.mark.anyio
async def test_queued_cancellation_cleans_up_empty_batch_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F7: empty _batch-* directory is cleaned up when cancelled while queued."""
    manager = _manager(tmp_path)
    empty_batch = tmp_path / "Inbox" / "_batch-empty-queued"
    empty_batch.mkdir(parents=True)
    source = empty_batch / "one.eml"
    source.write_bytes(b"Subject: x\n\n")
    manager._lock = lock = _GatedLock()
    job_id, task, record = await _start(manager, "directory", empty_batch)
    # Gate the runner's first lock acquisition (not create_job's).
    lock.gate = lambda: asyncio.current_task() is task
    source.unlink()
    await asyncio.wait_for(lock.reached.wait(), 5)
    task.cancel()
    lock.opened.set()
    await _finish(task)

    assert task.cancelled()
    assert record.status == "cancelled"
    assert not empty_batch.exists()
