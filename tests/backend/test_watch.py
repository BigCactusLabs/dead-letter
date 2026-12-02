from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from watchfiles import Change

from dead_letter.backend.filesystem import FilesystemBrowser
from dead_letter.backend.schemas import ErrorItem, JobCreateRequest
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

