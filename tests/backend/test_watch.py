from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

import pytest
from watchfiles import Change

from dead_letter.backend.filesystem import FilesystemBrowser
from dead_letter.backend.schemas import ErrorItem, JobCreateRequest, JobOptions
from dead_letter.backend.watch import WatchManager


@pytest.fixture
def browser(tmp_path: Path) -> FilesystemBrowser:
    (tmp_path / "mail").mkdir()
    return FilesystemBrowser(root=tmp_path)


class _NoopJobManager:
    async def create_job(self, request: JobCreateRequest, *, origin: str = "manual") -> object:
        _ = request
        return object()


@pytest.mark.anyio
async def test_watch_manager_start_and_stop_uses_absolute_status_path(
    browser: FilesystemBrowser, monkeypatch
) -> None:
    stop_started = asyncio.Event()

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        stop_started.set()
        await stop_event.wait()
        if False:  # pragma: no cover - async generator marker
            yield set()

    import dead_letter.backend.watch as watch_mod

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)

    manager = WatchManager(browser=browser)
    await manager.start("mail", {}, _NoopJobManager())
    await asyncio.wait_for(stop_started.wait(), timeout=1.0)

    status = manager.status()
    assert status.active is True
    assert status.path == str((browser.root / "mail").resolve())

    await manager.stop()
    assert manager.status().active is False


@pytest.mark.anyio
async def test_watch_manager_dedupes_duplicate_events_for_same_file(
    browser: FilesystemBrowser, monkeypatch
) -> None:
    source = browser.root / "mail" / "new.eml"
    source.write_text("From: a@b\nSubject: hi\n\nHello\n", encoding="utf-8")
    created: list[object] = []
    processed = asyncio.Event()

    class JobManagerStub:
        async def create_job(self, request: JobCreateRequest, *, origin: str = "manual") -> object:
            created.append(request)
            processed.set()
            return object()

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        yield {
            (Change.added, str(source)),
            (Change.modified, str(source)),
            (Change.added, str(source)),
        }
        await stop_event.wait()

    async def fake_wait_for_stable_file(self, path: Path) -> Path:
        return path

    import dead_letter.backend.watch as watch_mod

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)
    monkeypatch.setattr(WatchManager, "_wait_for_stable_file", fake_wait_for_stable_file)

    manager = WatchManager(browser=browser, dedupe_window_seconds=60.0)
    await manager.start("mail", {}, JobManagerStub())
    await asyncio.wait_for(processed.wait(), timeout=1.0)
    await manager.stop()

    assert len(created) == 1
    assert created[0].mode == "file"
    assert created[0].input_path == str(source.resolve())
    assert manager.status().files_detected == 1
    assert manager.status().jobs_created == 1


@pytest.mark.anyio
async def test_watch_manager_rejects_paths_outside_root(browser: FilesystemBrowser) -> None:
    manager = WatchManager(browser=browser)

    with pytest.raises(PermissionError):
        await manager.start("../elsewhere", {}, _NoopJobManager())


@pytest.mark.anyio
async def test_watch_manager_resolves_symlink_target_path(browser: FilesystemBrowser, monkeypatch) -> None:
    target_dir = browser.root / "mail" / "nested"
    target_dir.mkdir()
    symlink_dir = browser.root / "mail" / "alias"
    symlink_dir.symlink_to(target_dir, target_is_directory=True)
    stop_started = asyncio.Event()

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        stop_started.set()
        await stop_event.wait()
        if False:  # pragma: no cover - async generator marker
            yield set()

    import dead_letter.backend.watch as watch_mod

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)

    manager = WatchManager(browser=browser)
    await manager.start("mail/alias", {}, _NoopJobManager())
    await asyncio.wait_for(stop_started.wait(), timeout=1.0)

    assert manager.status().path == str(target_dir.resolve())

    await manager.stop()


@pytest.mark.anyio
async def test_watch_manager_records_failures_and_keeps_watching(
    browser: FilesystemBrowser, monkeypatch
) -> None:
    failed = browser.root / "mail" / "failed.eml"
    succeeded = browser.root / "mail" / "succeeded.eml"
    failed.write_text("From: a@b\nSubject: failed\n\nHello\n", encoding="utf-8")
    succeeded.write_text("From: a@b\nSubject: ok\n\nHello\n", encoding="utf-8")
    created: list[object] = []
    processed = asyncio.Event()

    class JobManagerStub:
        async def create_job(self, request: JobCreateRequest, *, origin: str = "manual") -> object:
            if Path(request.input_path).name == failed.name:
                raise RuntimeError("boom")
            created.append(request)
            processed.set()
            return object()

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        yield {(Change.added, str(failed))}
        yield {(Change.added, str(succeeded))}
        await stop_event.wait()

    async def fake_wait_for_stable_file(self, path: Path) -> Path:
        return path

    import dead_letter.backend.watch as watch_mod

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)
    monkeypatch.setattr(WatchManager, "_wait_for_stable_file", fake_wait_for_stable_file)

    manager = WatchManager(browser=browser, dedupe_window_seconds=60.0)
    await manager.start("mail", {}, JobManagerStub())
    await asyncio.wait_for(processed.wait(), timeout=1.0)

    status = manager.status()
    assert status.active is True
    assert status.files_detected == 2
    assert status.jobs_created == 1
    assert status.failed_events == 1
    assert status.last_error == ErrorItem(
        path=str(failed.resolve()),
        code="watch_processing_error",
        message="boom",
        stage="backend",
    )

    await manager.stop()


@pytest.mark.anyio
async def test_watch_manager_skips_files_that_resolve_outside_active_watch_root(
    browser: FilesystemBrowser, monkeypatch
) -> None:
    inside_link = browser.root / "mail" / "escape.eml"
    outside_target = browser.root / "outside.eml"
    outside_target.write_text("From: a@b\nSubject: outside\n\nHello\n", encoding="utf-8")
    inside_link.symlink_to(outside_target)
    stop_started = asyncio.Event()
    created: list[JobCreateRequest] = []

    class JobManagerStub:
        async def create_job(self, request: JobCreateRequest, *, origin: str = "manual") -> object:
            _ = origin
            created.append(request)
            return object()

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        stop_started.set()
        await stop_event.wait()
        if False:  # pragma: no cover - async generator marker
            yield set()

    async def fake_wait_for_stable_file(self, path: Path) -> Path:
        return path.resolve()

    import dead_letter.backend.watch as watch_mod

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)
    monkeypatch.setattr(WatchManager, "_wait_for_stable_file", fake_wait_for_stable_file)

    manager = WatchManager(browser=browser)
    await manager.start("mail", {}, _NoopJobManager())
    await asyncio.wait_for(stop_started.wait(), timeout=1.0)

    await manager._process_candidate(inside_link.resolve(), {}, JobManagerStub())

    assert created == []
    assert manager.status().files_detected == 0
    assert manager.status().jobs_created == 0

    await manager.stop()


@pytest.mark.anyio
async def test_watch_manager_stop_clears_completed_task_state(
    browser: FilesystemBrowser, monkeypatch
) -> None:
    started = asyncio.Event()

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        started.set()
        if False:  # pragma: no cover - async generator marker
            yield set()

    import dead_letter.backend.watch as watch_mod

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)

    manager = WatchManager(browser=browser)
    await manager.start("mail", {}, _NoopJobManager())
    await asyncio.wait_for(started.wait(), timeout=1.0)

    for _ in range(100):
        if not manager.status().active:
            break
        await asyncio.sleep(0.01)

    assert manager.status().active is False

    await manager.stop()

    assert manager._task is None
    assert manager._stop_event is None


@pytest.mark.anyio
async def test_watch_manager_tracks_latest_created_job_id(
    browser: FilesystemBrowser, monkeypatch
) -> None:
    source = browser.root / "mail" / "new.eml"
    source.write_text("From: a@b\nSubject: hi\n\nHello\n", encoding="utf-8")
    processed = asyncio.Event()

    class JobManagerStub:
        async def create_job(self, request: JobCreateRequest, *, origin: str = "manual") -> object:
            _ = request
            processed.set()
            return type("_Job", (), {"id": "job-123"})()

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        yield {(Change.added, str(source))}
        await stop_event.wait()

    async def fake_wait_for_stable_file(self, path: Path) -> Path:
        return path

    import dead_letter.backend.watch as watch_mod

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)
    monkeypatch.setattr(WatchManager, "_wait_for_stable_file", fake_wait_for_stable_file)

    manager = WatchManager(browser=browser)
    await manager.start("mail", {}, JobManagerStub())
    await asyncio.wait_for(processed.wait(), timeout=1.0)
    await manager.stop()

    assert manager.status().latest_job_id == "job-123"


@pytest.mark.anyio
async def test_watch_manager_processes_existing_eml_files_on_start(
    browser: FilesystemBrowser, monkeypatch
) -> None:
    existing = browser.root / "mail" / "existing.eml"
    nested = browser.root / "mail" / "nested" / "older.eml"
    ignored = browser.root / "mail" / "notes.txt"
    existing.write_text("From: a@b\nSubject: existing\n\nHello\n", encoding="utf-8")
    nested.parent.mkdir()
    nested.write_text("From: a@b\nSubject: older\n\nHello\n", encoding="utf-8")
    ignored.write_text("notes", encoding="utf-8")
    created: list[JobCreateRequest] = []
    processed = asyncio.Event()

    class JobManagerStub:
        async def create_job(self, request: JobCreateRequest, *, origin: str = "manual") -> object:
            created.append(request)
            if len(created) == 2:
                processed.set()
            return object()

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        await stop_event.wait()
        if False:  # pragma: no cover - async generator marker
            yield set()

    async def fake_wait_for_stable_file(self, path: Path) -> Path:
        return path

    import dead_letter.backend.watch as watch_mod

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)
    monkeypatch.setattr(WatchManager, "_wait_for_stable_file", fake_wait_for_stable_file)

    manager = WatchManager(browser=browser, dedupe_window_seconds=60.0)
    await manager.start("mail", {}, JobManagerStub())
    await asyncio.wait_for(processed.wait(), timeout=1.0)
    await manager.stop()

    assert [request.input_path for request in created] == [
        str(existing.resolve()),
        str(nested.resolve()),
    ]
    assert manager.status().files_detected == 2
    assert manager.status().jobs_created == 2


@pytest.mark.anyio
async def test_watch_manager_freezes_startup_snapshot_at_start_time(
    browser: FilesystemBrowser, monkeypatch
) -> None:
    late = browser.root / "mail" / "late.eml"
    created: list[JobCreateRequest] = []
    processed = asyncio.Event()
    emit_event = asyncio.Event()

    class JobManagerStub:
        async def create_job(self, request: JobCreateRequest, *, origin: str = "manual") -> object:
            created.append(request)
            processed.set()
            return object()

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        await emit_event.wait()
        yield {(Change.added, str(late))}
        await stop_event.wait()

    async def fake_wait_for_stable_file(self, path: Path) -> Path:
        return path

    import dead_letter.backend.watch as watch_mod

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)
    monkeypatch.setattr(WatchManager, "_wait_for_stable_file", fake_wait_for_stable_file)

    manager = WatchManager(browser=browser, dedupe_window_seconds=60.0)
    await manager.start("mail", {}, JobManagerStub())
    late.write_text("From: a@b\nSubject: late\n\nHello\n", encoding="utf-8")
    await asyncio.sleep(0.05)

    assert created == []

    emit_event.set()
    await asyncio.wait_for(processed.wait(), timeout=1.0)
    await manager.stop()

    assert len(created) == 1
    assert created[0].input_path == str(late.resolve())

def _write_eml(path: Path, subject: str) -> None:
    path.write_text(f"From: a@b\nSubject: {subject}\n\nHello\n", encoding="utf-8")


class _RecordingJobManager:
    def __init__(self) -> None:
        self.paths: list[str] = []
        self.changed = asyncio.Event()

    async def create_job(self, request: JobCreateRequest, *, origin: str = "manual") -> object:
        assert origin == "watch"
        self.paths.append(request.input_path)
        self.changed.set()
        return object()

    async def wait_for_count(self, count: int, *, timeout: float) -> None:
        async def _wait() -> None:
            while len(self.paths) < count:
                self.changed.clear()
                await self.changed.wait()

        await asyncio.wait_for(_wait(), timeout=timeout)


@pytest.mark.anyio
async def test_watch_manager_sees_new_file_written_right_after_start_with_backlog(
    browser: FilesystemBrowser,
) -> None:
    # Real watchfiles watcher. With 300 backlog files and one 20 ms stability
    # sleep per file, serial reconciliation before awatch() leaves a window of
    # about 6 s in which a new file produces no live event.
    mail = browser.root / "mail"
    backlog = [mail / f"backlog-{index:03d}.eml" for index in range(300)]
    for index, path in enumerate(backlog):
        _write_eml(path, f"backlog {index}")
    jobs = _RecordingJobManager()
    manager = WatchManager(browser=browser, stable_poll_interval=0.02, dedupe_window_seconds=60.0)

    await manager.start("mail", {}, jobs)
    arrival = mail / "arrival.eml"
    _write_eml(arrival, "arrival")
    try:
        await jobs.wait_for_count(len(backlog) + 1, timeout=10.0)
        # Let any late or duplicate live event batch through before counting.
        await asyncio.sleep(0.6)
    finally:
        await manager.stop()

    expected = sorted(str(path.resolve()) for path in [*backlog, arrival])
    assert sorted(jobs.paths) == expected
    status = manager.status()
    assert status.files_detected == len(expected)
    assert status.jobs_created == len(expected)
    assert status.failed_events == 0


@pytest.mark.anyio
async def test_watch_manager_stop_during_backlog_reconciliation_cancels_cleanly(
    browser: FilesystemBrowser,
) -> None:
    mail = browser.root / "mail"
    backlog = [mail / f"backlog-{index:03d}.eml" for index in range(300)]
    for index, path in enumerate(backlog):
        _write_eml(path, f"backlog {index}")
    jobs = _RecordingJobManager()
    manager = WatchManager(browser=browser, stable_poll_interval=0.05)
    tasks_before = asyncio.all_tasks()

    await manager.start("mail", {}, jobs)
    await jobs.wait_for_count(1, timeout=5.0)
    loop = asyncio.get_running_loop()
    stop_started = loop.time()
    await manager.stop()
    stop_elapsed = loop.time() - stop_started
    submitted_at_stop = len(jobs.paths)
    await asyncio.sleep(0.3)

    assert stop_elapsed < 2.0
    assert 0 < submitted_at_stop < len(backlog)
    assert len(jobs.paths) == submitted_at_stop
    assert manager.status().active is False
    assert manager._task is None
    assert manager._stop_event is None
    leaked = {task for task in asyncio.all_tasks() - tasks_before if not task.done()}
    assert leaked == set()

@pytest.mark.anyio
async def test_watch_manager_bounds_concurrent_stability_checks(
    browser: FilesystemBrowser, monkeypatch
) -> None:
    mail = browser.root / "mail"
    for index in range(10):
        _write_eml(mail / f"backlog-{index}.eml", f"backlog {index}")
    in_flight = 0
    peak = 0
    release = asyncio.Event()

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        await stop_event.wait()
        if False:  # pragma: no cover - async generator marker
            yield set()

    async def fake_wait_for_stable_file(self, path: Path) -> Path:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        try:
            await release.wait()
        finally:
            in_flight -= 1
        return path

    import dead_letter.backend.watch as watch_mod

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)
    monkeypatch.setattr(WatchManager, "_wait_for_stable_file", fake_wait_for_stable_file)

    jobs = _RecordingJobManager()
    manager = WatchManager(browser=browser, max_concurrent_checks=3, max_pending_paths=4)
    await manager.start("mail", {}, jobs)
    for _ in range(50):
        if in_flight == 3:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    assert peak == 3

    release.set()
    await jobs.wait_for_count(10, timeout=2.0)
    await manager.stop()

    assert peak == 3
    assert len(jobs.paths) == 10


@pytest.mark.anyio
async def test_watch_manager_merges_live_event_for_pending_startup_path(
    browser: FilesystemBrowser, monkeypatch
) -> None:
    existing = browser.root / "mail" / "existing.eml"
    _write_eml(existing, "existing")
    checking = asyncio.Event()
    release = asyncio.Event()
    emitted = asyncio.Event()
    checks: list[Path] = []

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        await checking.wait()
        yield {(Change.modified, str(existing))}
        emitted.set()
        await stop_event.wait()

    async def fake_wait_for_stable_file(self, path: Path) -> Path:
        checks.append(path)
        checking.set()
        await release.wait()
        return path

    import dead_letter.backend.watch as watch_mod

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)
    monkeypatch.setattr(WatchManager, "_wait_for_stable_file", fake_wait_for_stable_file)

    jobs = _RecordingJobManager()
    # No dedupe window: only the pending set can merge the live event.
    manager = WatchManager(browser=browser, dedupe_window_seconds=0.0)
    await manager.start("mail", {}, jobs)
    await asyncio.wait_for(emitted.wait(), timeout=1.0)
    await asyncio.sleep(0.05)
    release.set()
    await jobs.wait_for_count(1, timeout=1.0)
    await asyncio.sleep(0.05)
    await manager.stop()

    assert checks == [existing.resolve()]
    assert jobs.paths == [str(existing.resolve())]


@pytest.mark.anyio
async def test_watch_manager_rechecks_path_modified_during_unsuccessful_check(
    browser: FilesystemBrowser, monkeypatch
) -> None:
    source = browser.root / "mail" / "arrival.eml"
    _write_eml(source, "arrival")
    checking = asyncio.Event()
    release = asyncio.Event()
    emitted = asyncio.Event()
    checks: list[Path] = []

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        await checking.wait()
        yield {(Change.modified, str(source))}
        emitted.set()
        await stop_event.wait()

    async def fake_wait_for_stable_file(self, path: Path) -> Path | None:
        checks.append(path)
        if len(checks) == 1:
            # The first check is still in flight when the final write lands,
            # and then gives up (as on a stability timeout).
            checking.set()
            await release.wait()
            return None
        return path

    import dead_letter.backend.watch as watch_mod

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)
    monkeypatch.setattr(WatchManager, "_wait_for_stable_file", fake_wait_for_stable_file)

    jobs = _RecordingJobManager()
    manager = WatchManager(browser=browser, dedupe_window_seconds=60.0)
    await manager.start("mail", {}, jobs)
    try:
        await asyncio.wait_for(emitted.wait(), timeout=1.0)
        await asyncio.sleep(0.05)
        release.set()
        await jobs.wait_for_count(1, timeout=1.0)
        await asyncio.sleep(0.05)
    finally:
        await manager.stop()

    assert checks == [source.resolve(), source.resolve()]
    assert jobs.paths == [str(source.resolve())]


@pytest.mark.anyio
async def test_watch_manager_does_not_recheck_unstable_path_without_new_event(
    browser: FilesystemBrowser, monkeypatch
) -> None:
    source = browser.root / "mail" / "partial.eml"
    _write_eml(source, "partial")
    checks: list[Path] = []
    checked = asyncio.Event()

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        await stop_event.wait()
        if False:  # pragma: no cover - async generator marker
            yield set()

    async def fake_wait_for_stable_file(self, path: Path) -> Path | None:
        checks.append(path)
        checked.set()
        return None

    import dead_letter.backend.watch as watch_mod

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)
    monkeypatch.setattr(WatchManager, "_wait_for_stable_file", fake_wait_for_stable_file)

    jobs = _RecordingJobManager()
    manager = WatchManager(browser=browser)
    await manager.start("mail", {}, jobs)
    await asyncio.wait_for(checked.wait(), timeout=1.0)
    await asyncio.sleep(0.1)
    await manager.stop()

    assert checks == [source.resolve()]
    assert jobs.paths == []


@pytest.mark.anyio
async def test_watch_manager_start_during_unfinished_stop_raises_and_keeps_handles(
    browser: FilesystemBrowser, monkeypatch
) -> None:
    source = browser.root / "mail" / "existing.eml"
    _write_eml(source, "existing")
    in_create = asyncio.Event()
    release = asyncio.Event()

    class SlowJobManager:
        async def create_job(self, request: JobCreateRequest, *, origin: str = "manual") -> object:
            _ = request, origin
            in_create.set()
            await release.wait()
            return object()

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        await stop_event.wait()
        if False:  # pragma: no cover - async generator marker
            yield set()

    async def fake_wait_for_stable_file(self, path: Path) -> Path:
        return path

    import dead_letter.backend.watch as watch_mod

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)
    monkeypatch.setattr(WatchManager, "_wait_for_stable_file", fake_wait_for_stable_file)

    manager = WatchManager(browser=browser)
    await manager.start("mail", {}, SlowJobManager())
    await asyncio.wait_for(in_create.wait(), timeout=1.0)

    # stop() now waits for the in-flight create_job of the first session.
    first_stop = asyncio.create_task(manager.stop())
    await asyncio.sleep(0.05)
    assert not first_stop.done()

    with pytest.raises(RuntimeError, match="watch session already active"):
        await manager.start("mail", {}, _NoopJobManager())

    release.set()
    await asyncio.wait_for(first_stop, timeout=2.0)
    assert manager._task is None
    assert manager._stop_event is None

    # Once the first stop has finished, a new session starts and stays stoppable.
    await manager.start("mail", {}, _NoopJobManager())
    second_task = manager._task
    assert second_task is not None
    assert manager.status().active is True
    await manager.stop()
    assert second_task.done()
    assert manager._task is None
    assert manager.status().active is False


@pytest.mark.anyio
async def test_watch_manager_stop_does_not_clear_state_of_newer_session(
    browser: FilesystemBrowser, monkeypatch
) -> None:
    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        await stop_event.wait()
        if False:  # pragma: no cover - async generator marker
            yield set()

    import dead_letter.backend.watch as watch_mod

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)

    manager = WatchManager(browser=browser)
    await manager.start("mail", {}, _NoopJobManager())
    first_task = manager._task
    assert first_task is not None
    second_start: list[asyncio.Task[None]] = []
    loop = asyncio.get_running_loop()

    def start_second_session(_task: asyncio.Task[None]) -> None:
        # Start the next session as soon as the first task ends, before the
        # pending stop() resumes. The eager task runs start() up to its first
        # suspension here, after it has installed the new session's state.
        second_start.append(
            asyncio.eager_task_factory(loop, manager.start("mail", {}, _NoopJobManager()))
        )

    first_task.add_done_callback(start_second_session)
    await manager.stop()

    assert len(second_start) == 1
    await asyncio.wait_for(second_start[0], timeout=1.0)
    second_task = manager._task
    assert second_task is not None
    assert second_task is not first_task
    assert manager._stop_event is not None
    assert manager.status().active is True

    await manager.stop()
    assert second_task.done()
    assert manager._task is None
    assert manager.status().active is False


@pytest.mark.anyio
async def test_watch_manager_drops_event_suppressed_when_received_despite_queue_delay(
    browser: FilesystemBrowser, monkeypatch
) -> None:
    mail = browser.root / "mail"
    blocker = mail / "blocker.eml"
    uploaded = mail / "uploaded.eml"
    blocker_checking = asyncio.Event()
    release_blocker = asyncio.Event()
    emit_upload = asyncio.Event()
    upload_emitted = asyncio.Event()

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        yield {(Change.added, str(blocker))}
        await emit_upload.wait()
        yield {(Change.added, str(uploaded))}
        upload_emitted.set()
        await stop_event.wait()

    async def fake_wait_for_stable_file(self, path: Path) -> Path:
        if path == blocker.resolve():
            blocker_checking.set()
            await release_blocker.wait()
        return path

    import dead_letter.backend.watch as watch_mod

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)
    monkeypatch.setattr(WatchManager, "_wait_for_stable_file", fake_wait_for_stable_file)

    jobs = _RecordingJobManager()
    # One worker, so the upload event queues behind the blocker for longer than
    # the dedupe window.
    manager = WatchManager(
        browser=browser, dedupe_window_seconds=0.2, max_concurrent_checks=1, max_pending_paths=2
    )
    await manager.start("mail", {}, jobs)
    try:
        await asyncio.wait_for(blocker_checking.wait(), timeout=1.0)
        _write_eml(blocker, "blocker")
        _write_eml(uploaded, "uploaded")
        manager.suppress_path(uploaded)
        emit_upload.set()
        await asyncio.wait_for(upload_emitted.wait(), timeout=1.0)
        await asyncio.sleep(0.35)
        release_blocker.set()
        await jobs.wait_for_count(1, timeout=1.0)
        await asyncio.sleep(0.1)
    finally:
        await manager.stop()

    assert jobs.paths == [str(blocker.resolve())]



async def _wait_first(*events: asyncio.Event) -> None:
    """Wait until any of ``events`` is set."""
    waiters = [asyncio.ensure_future(event.wait()) for event in events]
    try:
        await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for waiter in waiters:
            waiter.cancel()


class _FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _ChangingWhileChecked:
    """Fake live events and stability checks for files that keep changing.

    Until ``settled()`` is true, a check of one of ``paths`` waits until every
    one of them is being checked; one live batch then reports a change to each,
    and those checks fail as unstable. Every other check finds its file stable.
    """

    def __init__(self, paths: list[Path], settled: Callable[[], bool]) -> None:
        self.paths = {path.resolve() for path in paths}
        self.settled = settled
        self.checks: list[str] = []
        self._changed: dict[Path, asyncio.Event] = {}
        self._all_checking = asyncio.Event()

    async def awatch(self, _directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        while True:
            await _wait_first(self._all_checking, stop_event)
            if stop_event.is_set():
                return
            self._all_checking.clear()
            changed, self._changed = self._changed, {}
            yield {(Change.modified, str(path)) for path in changed}
            for event in changed.values():
                event.set()

    async def check(self, path: Path) -> Path | None:
        self.checks.append(path.name)
        if path not in self.paths or self.settled():
            return path
        changed = self._changed[path] = asyncio.Event()
        if self._changed.keys() == self.paths:
            self._all_checking.set()
        await changed.wait()
        return None

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import dead_letter.backend.watch as watch_mod

        files = self

        async def fake_wait_for_stable_file(_manager: WatchManager, path: Path) -> Path | None:
            return await files.check(path)

        monkeypatch.setattr(watch_mod, "awatch", self.awatch)
        monkeypatch.setattr(WatchManager, "_wait_for_stable_file", fake_wait_for_stable_file)


async def _wait_for_job(jobs: _RecordingJobManager, path: Path, *, timeout: float) -> None:
    async def _wait() -> None:
        while str(path.resolve()) not in jobs.paths:
            jobs.changed.clear()
            await jobs.changed.wait()

    await asyncio.wait_for(_wait(), timeout=timeout)


@pytest.mark.anyio
async def test_watch_uses_batch_arrival_time_when_resolving_paths(browser, monkeypatch):
    import dead_letter.backend.watch as watch_mod

    clock = _FakeClock()
    imported = browser.root / "mail" / "a-imported.eml"
    fresh = browser.root / "mail" / "b-fresh.eml"
    emit = asyncio.Event()
    manager = WatchManager(browser=browser, dedupe_window_seconds=5, max_concurrent_checks=1, stable_poll_interval=0.001)
    jobs = _RecordingJobManager()

    async def fake_awatch(_directory, *, stop_event, **kwargs):
        await emit.wait()
        yield {(Change.added, str(imported)), (Change.added, str(fresh))}
        await stop_event.wait()

    resolve = Path.resolve

    def slow_resolve(path, *args, **kwargs):
        if path == imported:
            clock.now = 1010.0
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(watch_mod, "monotonic", clock)
    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)
    await manager.start("mail", {}, jobs)
    try:
        _write_eml(imported, "imported")
        _write_eml(fresh, "fresh")
        manager.suppress_path(imported)
        manager.suppress_path(fresh)
        clock.now += 4
        manager.suppress_path(imported)
        clock.now += 1  # Only the renewed suppression is live at receipt.
        monkeypatch.setattr(Path, "resolve", slow_resolve)
        emit.set()
        await _wait_for_job(jobs, fresh, timeout=2)
    finally:
        await manager.stop()

    assert jobs.paths == [str(fresh)]


@pytest.mark.anyio
async def test_watch_manager_judges_suppression_for_whole_batch_before_waiting_for_queue_space(
    browser: FilesystemBrowser, monkeypatch
) -> None:
    mail = browser.root / "mail"
    held, queued, blocker, imported, last = (
        mail / name
        for name in ("a-held.eml", "b-queued.eml", "c-blocker.eml", "d-imported.eml", "e-last.eml")
    )
    clock = _FakeClock()
    held_checking = asyncio.Event()
    release_held = asyncio.Event()
    emit_rest = asyncio.Event()
    batch_received = asyncio.Event()

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        yield {(Change.added, str(held))}
        await emit_rest.wait()
        # The worker holds the first file, so this one fills the one-slot queue.
        yield {(Change.added, str(queued))}
        # The consumer handles a batch in the same step as the yield, up to its
        # first wait for queue space: here, the blocker's.
        batch_received.set()
        yield {(Change.added, str(blocker)), (Change.added, str(imported))}
        yield {(Change.added, str(last))}
        await stop_event.wait()

    async def fake_wait_for_stable_file(self, path: Path) -> Path:
        if path == held.resolve():
            held_checking.set()
            await release_held.wait()
        return path

    import dead_letter.backend.watch as watch_mod

    monkeypatch.setattr(watch_mod, "monotonic", clock)
    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)
    monkeypatch.setattr(WatchManager, "_wait_for_stable_file", fake_wait_for_stable_file)

    jobs = _RecordingJobManager()
    manager = WatchManager(
        browser=browser, dedupe_window_seconds=5.0, max_concurrent_checks=1, max_pending_paths=1
    )
    await manager.start("mail", {}, jobs)
    try:
        await asyncio.wait_for(held_checking.wait(), timeout=1.0)
        for path in (held, queued, blocker, imported, last):
            _write_eml(path, path.stem)
        manager.suppress_path(imported)
        emit_rest.set()
        await asyncio.wait_for(batch_received.wait(), timeout=1.0)
        # The batch sits behind a full queue while the upload's suppression
        # window ends.
        clock.now += 10.0
        release_held.set()
        await _wait_for_job(jobs, last, timeout=2.0)
    finally:
        await manager.stop()

    assert jobs.paths == [str(path.resolve()) for path in (held, queued, blocker, last)]


@pytest.mark.anyio
async def test_watch_manager_judges_suppression_for_startup_snapshot_before_waiting_for_queue_space(
    browser: FilesystemBrowser, monkeypatch
) -> None:
    mail = browser.root / "mail"
    held, queued, blocker, imported, last = (
        mail / name
        for name in ("a-held.eml", "b-queued.eml", "c-blocker.eml", "d-imported.eml", "e-last.eml")
    )
    for path in (held, queued, blocker, imported, last):
        _write_eml(path, path.stem)
    clock = _FakeClock()
    release_held = asyncio.Event()
    original_snapshot = WatchManager._snapshot_existing_eml_files

    def snapshot_during_upload(self, directory: Path) -> list[Path]:
        # An upload is published, and suppressed, while the startup snapshot runs.
        self.suppress_path(imported)
        return original_snapshot(self, directory)

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        await stop_event.wait()
        if False:  # pragma: no cover - async generator marker
            yield set()

    async def fake_wait_for_stable_file(self, path: Path) -> Path:
        if path == held.resolve():
            await release_held.wait()
        return path

    import dead_letter.backend.watch as watch_mod

    monkeypatch.setattr(watch_mod, "monotonic", clock)
    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)
    monkeypatch.setattr(WatchManager, "_snapshot_existing_eml_files", snapshot_during_upload)
    monkeypatch.setattr(WatchManager, "_wait_for_stable_file", fake_wait_for_stable_file)

    jobs = _RecordingJobManager()
    manager = WatchManager(
        browser=browser, dedupe_window_seconds=5.0, max_concurrent_checks=1, max_pending_paths=1
    )
    await manager.start("mail", {}, jobs)
    try:
        # The worker holds the first file, so the rest of the snapshot waits
        # behind a full queue while the upload's suppression window ends.
        clock.now += 10.0
        release_held.set()
        await _wait_for_job(jobs, last, timeout=2.0)
    finally:
        await manager.stop()

    assert jobs.paths == [str(path.resolve()) for path in (held, queued, blocker, last)]


@pytest.mark.anyio
async def test_watch_manager_changing_file_does_not_starve_stable_file_with_one_worker(
    browser: FilesystemBrowser, monkeypatch
) -> None:
    mail = browser.root / "mail"
    changing = mail / "a-changing.eml"
    stable = mail / "b-stable.eml"
    _write_eml(changing, "changing")
    _write_eml(stable, "stable")
    jobs = _RecordingJobManager()
    # The changing file gets a live change during each of its checks until the
    # stable file queued behind it has been submitted.
    files = _ChangingWhileChecked([changing], settled=lambda: str(stable.resolve()) in jobs.paths)
    files.install(monkeypatch)

    manager = WatchManager(browser=browser, max_concurrent_checks=1, max_pending_paths=1)
    await manager.start("mail", {}, jobs)
    try:
        await jobs.wait_for_count(2, timeout=2.0)
    finally:
        await manager.stop()

    assert jobs.paths == [str(stable.resolve()), str(changing.resolve())]
    assert files.checks == [changing.name, stable.name, changing.name]


@pytest.mark.anyio
async def test_watch_manager_reschedules_without_deadlock_when_every_worker_holds_a_changing_file(
    browser: FilesystemBrowser, monkeypatch
) -> None:
    mail = browser.root / "mail"
    changing = [mail / "a-changing.eml", mail / "b-changing.eml"]
    stable = [mail / "c-stable.eml", mail / "d-stable.eml"]
    for path in (*changing, *stable):
        _write_eml(path, path.stem)
    jobs = _RecordingJobManager()
    stable_jobs = {str(path.resolve()) for path in stable}
    files = _ChangingWhileChecked(changing, settled=lambda: stable_jobs <= set(jobs.paths))
    files.install(monkeypatch)

    # Both workers hold a changing file while the stable files fill the queue,
    # so both failed checks reschedule into a full queue.
    manager = WatchManager(browser=browser, max_concurrent_checks=2, max_pending_paths=2)
    await manager.start("mail", {}, jobs)
    try:
        await jobs.wait_for_count(4, timeout=2.0)
    finally:
        await manager.stop()

    assert set(jobs.paths[:2]) == stable_jobs
    assert sorted(jobs.paths) == sorted(str(path.resolve()) for path in (*changing, *stable))
    assert sorted(files.checks) == sorted(path.name for path in (*changing, *changing, *stable))


@pytest.mark.anyio
async def test_watch_manager_merges_live_event_for_rescheduled_path(
    browser: FilesystemBrowser, monkeypatch
) -> None:
    mail = browser.root / "mail"
    changing = mail / "a-changing.eml"
    blocker = mail / "b-blocker.eml"
    last = mail / "c-last.eml"
    _write_eml(changing, "changing")
    _write_eml(blocker, "blocker")
    changing_checking = asyncio.Event()
    change_reported = asyncio.Event()
    blocker_checking = asyncio.Event()
    release_blocker = asyncio.Event()
    events_sent = asyncio.Event()
    checks: list[str] = []

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        await changing_checking.wait()
        yield {(Change.modified, str(changing))}
        change_reported.set()
        await blocker_checking.wait()
        # The changing file now waits in the queue for its recheck: this event
        # must merge with it instead of queueing the path a second time.
        yield {(Change.modified, str(changing))}
        _write_eml(last, "last")
        yield {(Change.added, str(last))}
        events_sent.set()
        await stop_event.wait()

    async def fake_wait_for_stable_file(self, path: Path) -> Path | None:
        checks.append(path.name)
        if path == changing.resolve() and not change_reported.is_set():
            changing_checking.set()
            await change_reported.wait()
            return None
        if path == blocker.resolve():
            blocker_checking.set()
            await release_blocker.wait()
        return path

    import dead_letter.backend.watch as watch_mod

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)
    monkeypatch.setattr(WatchManager, "_wait_for_stable_file", fake_wait_for_stable_file)

    jobs = _RecordingJobManager()
    # No dedupe window: only the pending set can merge the event. One worker,
    # so jobs follow queue order and the last file's job comes after any other;
    # room in the queue for a second copy, so one would show up as a job.
    manager = WatchManager(
        browser=browser, dedupe_window_seconds=0.0, max_concurrent_checks=1, max_pending_paths=3
    )
    await manager.start("mail", {}, jobs)
    try:
        await asyncio.wait_for(events_sent.wait(), timeout=1.0)
        release_blocker.set()
        await _wait_for_job(jobs, last, timeout=2.0)
    finally:
        await manager.stop()

    assert jobs.paths == [str(path.resolve()) for path in (blocker, changing, last)]
    assert checks == [changing.name, blocker.name, changing.name, last.name]


@pytest.mark.anyio
@pytest.mark.parametrize("shutdown", ["stop", "cancel"])
async def test_watch_manager_shuts_down_cleanly_with_rescheduled_candidates_queued(
    browser: FilesystemBrowser, monkeypatch, shutdown: str
) -> None:
    mail = browser.root / "mail"
    changing = [mail / "a-changing.eml", mail / "b-changing.eml"]
    stalled = [mail / "c-stalled.eml", mail / "d-stalled.eml"]
    for path in (*changing, *stalled):
        _write_eml(path, path.stem)
    files = _ChangingWhileChecked(changing, settled=lambda: False)
    files.install(monkeypatch)
    stalled_paths = {path.resolve() for path in stalled}
    stalled_checking: set[Path] = set()
    both_stalled = asyncio.Event()

    async def fake_wait_for_stable_file(self, path: Path) -> Path | None:
        if path not in stalled_paths:
            return await files.check(path)
        # Like the real check, a stalled one gives up once stop is requested.
        stalled_checking.add(path)
        if stalled_checking == stalled_paths:
            both_stalled.set()
        await self._stop_event.wait()
        return None

    monkeypatch.setattr(WatchManager, "_wait_for_stable_file", fake_wait_for_stable_file)

    jobs = _RecordingJobManager()
    tasks_before = asyncio.all_tasks()
    manager = WatchManager(browser=browser, max_concurrent_checks=2, max_pending_paths=2)
    await manager.start("mail", {}, jobs)
    # Both changing files failed a check and were rescheduled into the queue,
    # behind the stalled files the workers now hold.
    await asyncio.wait_for(both_stalled.wait(), timeout=2.0)

    loop = asyncio.get_running_loop()
    started = loop.time()
    if shutdown == "cancel":
        task = manager._task
        assert task is not None
        task.cancel()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=2.0)
    await manager.stop()
    elapsed = loop.time() - started

    assert elapsed < 2.0
    assert jobs.paths == []
    assert files.checks == [path.name for path in changing]
    assert manager.status().active is False
    assert manager._task is None
    assert manager._stop_event is None
    leaked = {task for task in asyncio.all_tasks() - tasks_before if not task.done()}
    assert leaked == set()

@pytest.mark.anyio
async def test_watch_skips_appledouble_but_accepts_mail_with_the_same_prefix(browser):
    root = (browser.root / "mail").resolve()
    manager = WatchManager(browser=browser, stable_observations_required=1, stable_poll_interval=0.001)
    manager._status.path = str(root)
    jobs = _NoopJobManager()
    sidecar = root / "._hello.eml"
    sidecar.write_bytes(b"\x00\x05\x16\x07\x00\x02\x00\x00" + bytes(32))
    message = root / "._literal.eml"
    message.write_bytes(b"Subject: actual mail\n\nHello")

    assert await manager._process_candidate(sidecar, JobOptions(), jobs)
    assert manager.status().jobs_created == 0
    assert await manager._process_candidate(message, JobOptions(), jobs)
    assert manager.status().jobs_created == 1


@pytest.mark.anyio
async def test_watch_ignores_vanished_appledouble_sidecar_without_recording_failure(
    browser: FilesystemBrowser, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dead_letter.backend.watch as watch_mod

    mail = (browser.root / "mail").resolve()
    ghost = mail / "._vanished.eml"
    ghost.write_bytes(b"\x00\x05\x16\x07\x00\x02\x00\x00")
    mid_open = mail / "._vanished-mid-open.eml"
    swapped = mail / "._swapped.eml"

    emit_mid_open = asyncio.Event()
    emit_swapped = asyncio.Event()
    ghost_processed = asyncio.Event()
    mid_open_processed = asyncio.Event()
    swapped_failed = asyncio.Event()

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        await emit_mid_open.wait()
        yield {(Change.added, str(mid_open))}
        await emit_swapped.wait()
        yield {(Change.added, str(swapped))}
        await stop_event.wait()

    real_wait = WatchManager._wait_for_stable_file
    real_is_appledouble = watch_mod._is_appledouble
    real_process = WatchManager._process_candidate

    async def vanishing_wait(self: WatchManager, path: Path) -> Path | None:
        resolved = await real_wait(self, path)
        if resolved == ghost:
            ghost.unlink()
        return resolved

    def racing_is_appledouble(path: Path) -> bool:
        if path == mid_open:
            raise FileNotFoundError(path)
        if path == swapped:
            raise OSError("Watch candidate changed before reading its header")
        return real_is_appledouble(path)

    async def observed_process(self: WatchManager, candidate: Path, options: JobOptions, job_manager) -> bool:
        try:
            return await real_process(self, candidate, options, job_manager)
        finally:
            if candidate == ghost:
                ghost_processed.set()
            elif candidate == mid_open:
                mid_open_processed.set()

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)
    monkeypatch.setattr(WatchManager, "_wait_for_stable_file", vanishing_wait)
    monkeypatch.setattr(WatchManager, "_process_candidate", observed_process)
    monkeypatch.setattr(watch_mod, "_is_appledouble", racing_is_appledouble)

    manager = WatchManager(browser=browser, stable_observations_required=1, stable_poll_interval=0.001)
    original_record_failure = manager._record_failure

    def observed_record_failure(path: Path | None, exc: Exception) -> None:
        original_record_failure(path, exc)
        if path == swapped:
            swapped_failed.set()

    manager._record_failure = observed_record_failure  # type: ignore[method-assign]

    await manager.start("mail", {}, _NoopJobManager())
    try:
        # Startup snapshot runs real _is_appledouble on ghost after it vanished before lstat().
        await asyncio.wait_for(ghost_processed.wait(), timeout=2.0)
        status_after_ghost = manager.status()
        assert status_after_ghost.failed_events == 0
        assert status_after_ghost.last_error is None
        assert status_after_ghost.files_detected == 0
        assert status_after_ghost.jobs_created == 0

        mid_open.write_bytes(b"Subject: synthetic\n\nBody\n")
        emit_mid_open.set()
        await asyncio.wait_for(mid_open_processed.wait(), timeout=2.0)
        status_after_mid_open = manager.status()
        assert status_after_mid_open.failed_events == 0
        assert status_after_mid_open.last_error is None
        assert status_after_mid_open.files_detected == 0
        assert status_after_mid_open.jobs_created == 0

        swapped.write_bytes(b"\x00\x05\x16\x07\x00\x02\x00\x00")
        emit_swapped.set()
        await asyncio.wait_for(swapped_failed.wait(), timeout=2.0)
        status_after_swapped = manager.status()
        assert status_after_swapped.failed_events == 1
        assert status_after_swapped.last_error is not None
        assert status_after_swapped.jobs_created == 0
    finally:
        await manager.stop()


@pytest.mark.anyio
async def test_watch_skips_appledouble_symlink_via_dot_underscore_name_on_snapshot_and_live(
    browser: FilesystemBrowser, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dead_letter.backend.watch as watch_mod

    mail = (browser.root / "mail").resolve()
    metadata = mail / "metadata.bin"
    metadata.write_bytes(b"\x00\x05\x16\x07\x00\x02\x00\x00" + bytes(32))
    snapshot_link = mail / "._snapshot.eml"
    live_link = mail / "._live.eml"
    real_mail = mail / "real.eml"
    try:
        snapshot_link.symlink_to(metadata)
    except OSError as exc:
        pytest.skip(f"cannot create symlink on this test volume: {exc}")

    emit_live = asyncio.Event()
    snapshot_processed = asyncio.Event()
    live_processed = asyncio.Event()
    real_processed = asyncio.Event()

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        await emit_live.wait()
        yield {(Change.added, str(live_link))}
        yield {(Change.added, str(real_mail))}
        await stop_event.wait()

    real_process = WatchManager._process_candidate

    async def observed_process(self: WatchManager, candidate: Path, options: JobOptions, job_manager) -> bool:
        try:
            return await real_process(self, candidate, options, job_manager)
        finally:
            if candidate == metadata.resolve() and not live_link.exists():
                snapshot_processed.set()
            elif candidate == metadata.resolve():
                live_processed.set()
            elif candidate == real_mail.resolve():
                real_processed.set()

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)
    monkeypatch.setattr(WatchManager, "_process_candidate", observed_process)

    jobs = _RecordingJobManager()
    manager = WatchManager(browser=browser, stable_observations_required=1, stable_poll_interval=0.001)
    await manager.start("mail", {}, jobs)
    try:
        await asyncio.wait_for(snapshot_processed.wait(), timeout=2.0)
        snapshot_link.unlink()
        live_link.symlink_to(metadata)
        _write_eml(real_mail, "real")
        emit_live.set()
        await asyncio.wait_for(live_processed.wait(), timeout=2.0)
        await asyncio.wait_for(real_processed.wait(), timeout=2.0)
    finally:
        await manager.stop()

    assert jobs.paths == [str(real_mail.resolve())]
    status = manager.status()
    assert status.jobs_created == 1
    assert status.failed_events == 0
    assert status.last_error is None


@pytest.mark.anyio
async def test_watch_ignores_dot_underscore_vanishing_before_stat_in_stability_check(
    browser: FilesystemBrowser, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dead_letter.backend.watch as watch_mod

    mail = (browser.root / "mail").resolve()
    ghost = mail / "._vanish-before-stat.eml"
    ghost.write_bytes(b"\x00\x05\x16\x07\x00\x02\x00\x00")
    processed = asyncio.Event()

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        await stop_event.wait()
        if False:  # pragma: no cover - async generator marker
            yield set()

    real_stat = Path.stat
    real_process = WatchManager._process_candidate
    raised_in_stat = False

    def vanishing_stat(self: Path, *args: object, **kwargs: object):
        nonlocal raised_in_stat
        if self == ghost and not raised_in_stat:
            ghost.unlink(missing_ok=True)
            raised_in_stat = True
            raise FileNotFoundError(self)
        return real_stat(self, *args, **kwargs)

    async def observed_process(self: WatchManager, candidate: Path, options: JobOptions, job_manager) -> bool:
        try:
            return await real_process(self, candidate, options, job_manager)
        finally:
            if candidate == ghost:
                processed.set()

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)
    monkeypatch.setattr(Path, "stat", vanishing_stat)
    monkeypatch.setattr(WatchManager, "_process_candidate", observed_process)

    manager = WatchManager(
        browser=browser,
        stable_observations_required=2,
        stable_poll_interval=0.005,
        stable_timeout_seconds=0.03,
    )
    await manager.start("mail", {}, _NoopJobManager())
    try:
        await asyncio.wait_for(processed.wait(), timeout=2.0)
    finally:
        await manager.stop()

    status = manager.status()
    assert raised_in_stat is True
    assert status.failed_events == 0
    assert status.last_error is None
    assert status.jobs_created == 0


@pytest.mark.anyio
async def test_reserve_upload_releases_reindexed_key_after_watch_start(
    browser: FilesystemBrowser, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dead_letter.backend.watch as watch_mod

    mail = (browser.root / "mail").resolve()
    alias_root = browser.root / "mail-alias"
    alias_root.symlink_to(mail)
    upload = mail / "reindexed.eml"
    other = mail / "other.eml"

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        await stop_event.wait()
        if False:  # pragma: no cover - async generator marker
            yield set()

    # Force _registration_path to return the symlink spelling so Watch startup
    # reindexes reserved uploads to a different key spelling than Path.resolve().
    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)
    monkeypatch.setattr(watch_mod, "_registration_path", lambda _resolved: alias_root)

    manager = WatchManager(browser=browser)
    old_key = upload
    new_key = alias_root / "reindexed.eml"
    assert old_key != new_key

    with manager.reserve_upload(other):
        with manager.reserve_upload(upload):
            assert manager._is_reserved_upload(old_key)
            await manager.start("mail", {}, _NoopJobManager())
            try:
                assert manager._is_reserved_upload(new_key)
            except BaseException:
                await manager.stop()
                raise
        # After the inner reservation exits, only `other` remains reserved;
        # neither old_key nor new_key stays stuck in _upload_path_keys.
        assert not manager._is_reserved_upload(new_key)
        assert not manager._is_reserved_upload(old_key)
        assert old_key not in manager._upload_path_keys
        assert new_key not in manager._upload_path_keys
        assert manager._is_reserved_upload(alias_root / "other.eml")

    try:
        assert not manager._upload_paths
        assert not manager._upload_path_keys
    finally:
        await manager.stop()
