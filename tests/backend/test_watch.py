from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest
from watchfiles import Change

from dead_letter.backend.watch import WatchError, WatchManager, WatchStatus, _file_signature
from dead_letter.core.types import ConvertOptions


@pytest.fixture
def mail(tmp_path: Path) -> Path:
    path = tmp_path.resolve() / "mail"
    path.mkdir()
    return path


def _patch_stability(monkeypatch: pytest.MonkeyPatch, check: Callable[..., Awaitable[Path | None]]) -> None:
    """Replace the stability check with ``check``, which returns the path once it is stable."""
    async def snapshot(self: WatchManager, path: Path):
        stable = await check(self, path)
        return None if stable is None else (stable, _file_signature(stable) or (0, 0, 0, 0))

    monkeypatch.setattr(WatchManager, "_wait_for_stable_snapshot", snapshot)


class _NoopProcessor:
    async def process_file(self, path: Path, options: ConvertOptions) -> object:
        return object()


@pytest.mark.anyio
async def test_watch_manager_start_and_stop_uses_absolute_status_path(
    mail: Path, monkeypatch
) -> None:
    stop_started = asyncio.Event()

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        stop_started.set()
        await stop_event.wait()
        if False:  # pragma: no cover - async generator marker
            yield set()

    import dead_letter.backend.watch as watch_mod

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)

    manager = WatchManager()
    await manager.start(mail, ConvertOptions(), _NoopProcessor())
    await asyncio.wait_for(stop_started.wait(), timeout=1.0)

    status = manager.status()
    assert status.active is True
    assert status.path == str(mail)

    await manager.stop()
    assert manager.status().active is False


@pytest.mark.anyio
async def test_watch_manager_dedupes_duplicate_events_for_same_file(
    mail: Path, monkeypatch
) -> None:
    source = mail / "new.eml"
    source.write_text("From: a@b\nSubject: hi\n\nHello\n", encoding="utf-8")
    created: list[Path] = []
    processed = asyncio.Event()

    class ProcessorStub:
        async def process_file(self, path: Path, options: ConvertOptions) -> object:
            created.append(path)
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
    _patch_stability(monkeypatch, fake_wait_for_stable_file)

    manager = WatchManager(dedupe_window_seconds=60.0)
    await manager.start(mail, ConvertOptions(), ProcessorStub())
    await asyncio.wait_for(processed.wait(), timeout=1.0)
    await manager.stop()

    assert len(created) == 1
    assert created[0] == source.resolve()
    assert manager.status().files_detected == 1
    assert manager.status().files_processed == 1


@pytest.mark.anyio
async def test_watch_manager_resolves_symlink_target_path(mail: Path, monkeypatch) -> None:
    target_dir = mail / "nested"
    target_dir.mkdir()
    symlink_dir = mail / "alias"
    symlink_dir.symlink_to(target_dir, target_is_directory=True)
    stop_started = asyncio.Event()

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        stop_started.set()
        await stop_event.wait()
        if False:  # pragma: no cover - async generator marker
            yield set()

    import dead_letter.backend.watch as watch_mod

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)

    manager = WatchManager()
    await manager.start(mail / "alias", ConvertOptions(), _NoopProcessor())
    await asyncio.wait_for(stop_started.wait(), timeout=1.0)

    assert manager.status().path == str(target_dir.resolve())

    await manager.stop()


@pytest.mark.anyio
async def test_watch_manager_records_failures_and_keeps_watching(
    mail: Path, monkeypatch
) -> None:
    failed = mail / "failed.eml"
    succeeded = mail / "succeeded.eml"
    failed.write_text("From: a@b\nSubject: failed\n\nHello\n", encoding="utf-8")
    succeeded.write_text("From: a@b\nSubject: ok\n\nHello\n", encoding="utf-8")
    created: list[Path] = []
    processed = asyncio.Event()

    class ProcessorStub:
        async def process_file(self, path: Path, options: ConvertOptions) -> object:
            if path.name == failed.name:
                raise RuntimeError("boom")
            created.append(path)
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
    _patch_stability(monkeypatch, fake_wait_for_stable_file)

    manager = WatchManager(dedupe_window_seconds=60.0)
    await manager.start(mail, ConvertOptions(), ProcessorStub())
    await asyncio.wait_for(processed.wait(), timeout=1.0)

    status = manager.status()
    assert status.active is True
    assert status.files_detected == 2
    assert status.files_processed == 1
    assert status.failed_events == 1
    assert status.last_error == WatchError(
        path=str(failed.resolve()),
        code="watch_processing_error",
        message="boom",
        stage="watch",
    )

    await manager.stop()


@pytest.mark.anyio
async def test_watch_manager_skips_files_that_resolve_outside_active_watch_root(
    mail: Path, monkeypatch
) -> None:
    inside_link = mail / "escape.eml"
    outside_target = mail.parent / "outside.eml"
    outside_target.write_text("From: a@b\nSubject: outside\n\nHello\n", encoding="utf-8")
    inside_link.symlink_to(outside_target)
    stop_started = asyncio.Event()
    created: list[Path] = []

    class ProcessorStub:
        async def process_file(self, path: Path, options: ConvertOptions) -> object:
            created.append(path)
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
    _patch_stability(monkeypatch, fake_wait_for_stable_file)

    manager = WatchManager()
    await manager.start(mail, ConvertOptions(), _NoopProcessor())
    await asyncio.wait_for(stop_started.wait(), timeout=1.0)

    await manager._process_candidate(inside_link.resolve(), ConvertOptions(), ProcessorStub())

    assert created == []
    assert manager.status().files_detected == 0
    assert manager.status().files_processed == 0

    await manager.stop()


@pytest.mark.anyio
async def test_watch_manager_stop_clears_completed_task_state(
    mail: Path, monkeypatch
) -> None:
    started = asyncio.Event()

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        started.set()
        if False:  # pragma: no cover - async generator marker
            yield set()

    import dead_letter.backend.watch as watch_mod

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)

    manager = WatchManager()
    await manager.start(mail, ConvertOptions(), _NoopProcessor())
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
async def test_watch_manager_processes_existing_eml_files_on_start(
    mail: Path, monkeypatch
) -> None:
    existing = mail / "existing.eml"
    nested = mail / "nested" / "older.eml"
    ignored = mail / "notes.txt"
    existing.write_text("From: a@b\nSubject: existing\n\nHello\n", encoding="utf-8")
    nested.parent.mkdir()
    nested.write_text("From: a@b\nSubject: older\n\nHello\n", encoding="utf-8")
    ignored.write_text("notes", encoding="utf-8")
    created: list[Path] = []
    processed = asyncio.Event()

    class ProcessorStub:
        async def process_file(self, path: Path, options: ConvertOptions) -> object:
            created.append(path)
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
    _patch_stability(monkeypatch, fake_wait_for_stable_file)

    manager = WatchManager(dedupe_window_seconds=60.0)
    await manager.start(mail, ConvertOptions(), ProcessorStub())
    await asyncio.wait_for(processed.wait(), timeout=1.0)
    await manager.stop()

    assert created == [existing.resolve(), nested.resolve()]
    assert manager.status().files_detected == 2
    assert manager.status().files_processed == 2


@pytest.mark.anyio
async def test_watch_manager_freezes_startup_snapshot_at_start_time(
    mail: Path, monkeypatch
) -> None:
    late = mail / "late.eml"
    created: list[Path] = []
    processed = asyncio.Event()
    emit_event = asyncio.Event()

    class ProcessorStub:
        async def process_file(self, path: Path, options: ConvertOptions) -> object:
            created.append(path)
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
    _patch_stability(monkeypatch, fake_wait_for_stable_file)

    manager = WatchManager(dedupe_window_seconds=60.0)
    await manager.start(mail, ConvertOptions(), ProcessorStub())
    late.write_text("From: a@b\nSubject: late\n\nHello\n", encoding="utf-8")
    await asyncio.sleep(0.05)

    assert created == []

    emit_event.set()
    await asyncio.wait_for(processed.wait(), timeout=1.0)
    await manager.stop()

    assert len(created) == 1
    assert created[0] == late.resolve()

def _write_eml(path: Path, subject: str) -> None:
    path.write_text(f"From: a@b\nSubject: {subject}\n\nHello\n", encoding="utf-8")


class _RecordingProcessor:
    def __init__(self) -> None:
        self.paths: list[str] = []
        self.changed = asyncio.Event()

    async def process_file(self, path: Path, options: ConvertOptions) -> object:
        self.paths.append(str(path))
        self.changed.set()
        return object()

    async def wait_for_count(self, count: int, *, timeout: float) -> None:
        async def _wait() -> None:
            while len(self.paths) < count:
                self.changed.clear()
                await self.changed.wait()

        await asyncio.wait_for(_wait(), timeout=timeout)


@pytest.mark.anyio
@pytest.mark.parametrize("watch_backend", ["polling", "native"])
async def test_watch_manager_sees_new_file_written_right_after_start_with_backlog(
    mail: Path, monkeypatch: pytest.MonkeyPatch, watch_backend: str,
) -> None:
    if watch_backend == "polling":
        monkeypatch.setenv("WATCHFILES_FORCE_POLLING", "true")
    else:
        monkeypatch.delenv("WATCHFILES_FORCE_POLLING", raising=False)
    # Real watchfiles watcher. With 300 backlog files and one 20 ms stability
    # sleep per file, serial reconciliation before awatch() leaves a window of
    # about 6 s in which a new file produces no live event.
    backlog = [mail / f"backlog-{index:03d}.eml" for index in range(300)]
    for index, path in enumerate(backlog):
        _write_eml(path, f"backlog {index}")
    processor = _RecordingProcessor()
    manager = WatchManager(stable_poll_interval=0.02, dedupe_window_seconds=60.0)

    await manager.start(mail, ConvertOptions(), processor)
    arrival = mail / "arrival.eml"
    _write_eml(arrival, "arrival")
    try:
        await processor.wait_for_count(len(backlog) + 1, timeout=10.0)
        # Let any late or duplicate live event batch through before counting.
        await asyncio.sleep(0.6)
    finally:
        await manager.stop()

    expected = sorted(str(path.resolve()) for path in [*backlog, arrival])
    assert sorted(processor.paths) == expected
    status = manager.status()
    assert status.files_detected == len(expected)
    assert status.files_processed == len(expected)
    assert status.failed_events == 0


@pytest.mark.anyio
async def test_watch_manager_stop_during_backlog_reconciliation_cancels_cleanly(
    mail: Path,
) -> None:
    backlog = [mail / f"backlog-{index:03d}.eml" for index in range(300)]
    for index, path in enumerate(backlog):
        _write_eml(path, f"backlog {index}")
    processor = _RecordingProcessor()
    manager = WatchManager(stable_poll_interval=0.05)
    tasks_before = asyncio.all_tasks()

    await manager.start(mail, ConvertOptions(), processor)
    await processor.wait_for_count(1, timeout=5.0)
    loop = asyncio.get_running_loop()
    stop_started = loop.time()
    await manager.stop()
    stop_elapsed = loop.time() - stop_started
    submitted_at_stop = len(processor.paths)
    await asyncio.sleep(0.3)

    assert stop_elapsed < 2.0
    assert 0 < submitted_at_stop < len(backlog)
    assert len(processor.paths) == submitted_at_stop
    assert manager.status().active is False
    assert manager._task is None
    assert manager._stop_event is None
    leaked = {task for task in asyncio.all_tasks() - tasks_before if not task.done()}
    assert leaked == set()

@pytest.mark.anyio
async def test_watch_manager_bounds_concurrent_stability_checks(
    mail: Path, monkeypatch
) -> None:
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
    _patch_stability(monkeypatch, fake_wait_for_stable_file)

    processor = _RecordingProcessor()
    manager = WatchManager(max_concurrent_checks=3, max_pending_paths=4)
    await manager.start(mail, ConvertOptions(), processor)
    for _ in range(50):
        if in_flight == 3:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    assert peak == 3

    release.set()
    await processor.wait_for_count(10, timeout=2.0)
    await manager.stop()

    assert peak == 3
    assert len(processor.paths) == 10


@pytest.mark.anyio
async def test_watch_manager_merges_live_event_for_pending_startup_path(
    mail: Path, monkeypatch
) -> None:
    existing = mail / "existing.eml"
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
    _patch_stability(monkeypatch, fake_wait_for_stable_file)

    processor = _RecordingProcessor()
    # No dedupe window: only the pending set can merge the live event.
    manager = WatchManager(dedupe_window_seconds=0.0)
    await manager.start(mail, ConvertOptions(), processor)
    await asyncio.wait_for(emitted.wait(), timeout=1.0)
    await asyncio.sleep(0.05)
    release.set()
    await processor.wait_for_count(1, timeout=1.0)
    await asyncio.sleep(0.05)
    await manager.stop()

    assert checks == [existing.resolve()]
    assert processor.paths == [str(existing.resolve())]


@pytest.mark.anyio
async def test_watch_manager_rechecks_path_modified_during_unsuccessful_check(
    mail: Path, monkeypatch
) -> None:
    source = mail / "arrival.eml"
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
    _patch_stability(monkeypatch, fake_wait_for_stable_file)

    processor = _RecordingProcessor()
    manager = WatchManager(dedupe_window_seconds=60.0)
    await manager.start(mail, ConvertOptions(), processor)
    try:
        await asyncio.wait_for(emitted.wait(), timeout=1.0)
        await asyncio.sleep(0.05)
        release.set()
        await processor.wait_for_count(1, timeout=1.0)
        await asyncio.sleep(0.05)
    finally:
        await manager.stop()

    assert checks == [source.resolve(), source.resolve()]
    assert processor.paths == [str(source.resolve())]


@pytest.mark.anyio
async def test_watch_manager_does_not_recheck_unstable_path_without_new_event(
    mail: Path, monkeypatch
) -> None:
    source = mail / "partial.eml"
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
    _patch_stability(monkeypatch, fake_wait_for_stable_file)

    processor = _RecordingProcessor()
    manager = WatchManager()
    await manager.start(mail, ConvertOptions(), processor)
    await asyncio.wait_for(checked.wait(), timeout=1.0)
    await asyncio.sleep(0.1)
    await manager.stop()

    assert checks == [source.resolve()]
    assert processor.paths == []


@pytest.mark.anyio
async def test_watch_manager_start_during_unfinished_stop_raises_and_keeps_handles(
    mail: Path, monkeypatch
) -> None:
    source = mail / "existing.eml"
    _write_eml(source, "existing")
    in_process = asyncio.Event()
    release = asyncio.Event()

    class SlowProcessor:
        async def process_file(self, path: Path, options: ConvertOptions) -> object:
            in_process.set()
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
    _patch_stability(monkeypatch, fake_wait_for_stable_file)

    manager = WatchManager()
    await manager.start(mail, ConvertOptions(), SlowProcessor())
    await asyncio.wait_for(in_process.wait(), timeout=1.0)

    # stop() now waits for the in-flight process_file of the first session.
    first_stop = asyncio.create_task(manager.stop())
    await asyncio.sleep(0.05)
    assert not first_stop.done()

    with pytest.raises(RuntimeError, match="watch session already active"):
        await manager.start(mail, ConvertOptions(), _NoopProcessor())

    release.set()
    await asyncio.wait_for(first_stop, timeout=2.0)
    assert manager._task is None
    assert manager._stop_event is None

    # Once the first stop has finished, a new session starts and stays stoppable.
    await manager.start(mail, ConvertOptions(), _NoopProcessor())
    second_task = manager._task
    assert second_task is not None
    assert manager.status().active is True
    await manager.stop()
    assert second_task.done()
    assert manager._task is None
    assert manager.status().active is False


@pytest.mark.anyio
async def test_watch_manager_stop_does_not_clear_state_of_newer_session(
    mail: Path, monkeypatch
) -> None:
    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        await stop_event.wait()
        if False:  # pragma: no cover - async generator marker
            yield set()

    import dead_letter.backend.watch as watch_mod

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)

    manager = WatchManager()
    await manager.start(mail, ConvertOptions(), _NoopProcessor())
    first_task = manager._task
    assert first_task is not None
    second_start: list[asyncio.Task[None]] = []
    loop = asyncio.get_running_loop()

    def start_second_session(_task: asyncio.Task[None]) -> None:
        # Start the next session as soon as the first task ends, before the
        # pending stop() resumes. The eager task runs start() up to its first
        # suspension here, after it has installed the new session's state.
        second_start.append(
            asyncio.eager_task_factory(loop, manager.start(mail, ConvertOptions(), _NoopProcessor()))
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
async def test_watch_manager_drops_duplicate_judged_when_received_despite_queue_delay(
    mail: Path, monkeypatch
) -> None:
    blocker = mail / "blocker.eml"
    repeated = mail / "repeated.eml"
    blocker_checking = asyncio.Event()
    release_blocker = asyncio.Event()
    emit_repeat = asyncio.Event()
    repeat_emitted = asyncio.Event()

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        yield {(Change.added, str(blocker))}
        await emit_repeat.wait()
        yield {(Change.added, str(repeated))}
        repeat_emitted.set()
        await stop_event.wait()

    async def fake_wait_for_stable_file(self, path: Path) -> Path:
        if path == blocker.resolve():
            blocker_checking.set()
            await release_blocker.wait()
        return path

    import dead_letter.backend.watch as watch_mod

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)
    _patch_stability(monkeypatch, fake_wait_for_stable_file)

    processor = _RecordingProcessor()
    # One worker, so the repeated event queues behind the blocker for longer than
    # the dedupe window.
    manager = WatchManager(
        dedupe_window_seconds=0.2, max_concurrent_checks=1, max_pending_paths=2
    )
    await manager.start(mail, ConvertOptions(), processor)
    try:
        await asyncio.wait_for(blocker_checking.wait(), timeout=1.0)
        _write_eml(blocker, "blocker")
        _write_eml(repeated, "repeated")
        manager._remember_recent_path(repeated)
        emit_repeat.set()
        await asyncio.wait_for(repeat_emitted.wait(), timeout=1.0)
        await asyncio.sleep(0.35)
        release_blocker.set()
        await processor.wait_for_count(1, timeout=1.0)
        await asyncio.sleep(0.1)
    finally:
        await manager.stop()

    assert processor.paths == [str(blocker.resolve())]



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
        _patch_stability(monkeypatch, fake_wait_for_stable_file)


async def _wait_for_path(processor: _RecordingProcessor, path: Path, *, timeout: float) -> None:
    async def _wait() -> None:
        while str(path.resolve()) not in processor.paths:
            processor.changed.clear()
            await processor.changed.wait()

    await asyncio.wait_for(_wait(), timeout=timeout)


@pytest.mark.anyio
async def test_watch_uses_batch_arrival_time_when_resolving_paths(mail, monkeypatch):
    import dead_letter.backend.watch as watch_mod

    clock = _FakeClock()
    imported = mail / "a-imported.eml"
    fresh = mail / "b-fresh.eml"
    emit = asyncio.Event()
    manager = WatchManager(dedupe_window_seconds=5, max_concurrent_checks=1, stable_poll_interval=0.001)
    processor = _RecordingProcessor()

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
    await manager.start(mail, ConvertOptions(), processor)
    try:
        _write_eml(imported, "imported")
        _write_eml(fresh, "fresh")
        manager._remember_recent_path(imported)
        manager._remember_recent_path(fresh)
        clock.now += 4
        manager._remember_recent_path(imported)
        clock.now += 1  # Only the renewed entry is live at receipt.
        monkeypatch.setattr(Path, "resolve", slow_resolve)
        emit.set()
        await _wait_for_path(processor, fresh, timeout=2)
    finally:
        await manager.stop()

    assert processor.paths == [str(fresh)]


@pytest.mark.anyio
async def test_watch_manager_judges_duplicates_for_whole_batch_before_waiting_for_queue_space(
    mail: Path, monkeypatch
) -> None:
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
    _patch_stability(monkeypatch, fake_wait_for_stable_file)

    processor = _RecordingProcessor()
    manager = WatchManager(
        dedupe_window_seconds=5.0, max_concurrent_checks=1, max_pending_paths=1
    )
    await manager.start(mail, ConvertOptions(), processor)
    try:
        await asyncio.wait_for(held_checking.wait(), timeout=1.0)
        for path in (held, queued, blocker, imported, last):
            _write_eml(path, path.stem)
        manager._remember_recent_path(imported)
        emit_rest.set()
        await asyncio.wait_for(batch_received.wait(), timeout=1.0)
        # The batch sits behind a full queue while the imported file's
        # dedupe window ends.
        clock.now += 10.0
        release_held.set()
        await _wait_for_path(processor, last, timeout=2.0)
    finally:
        await manager.stop()

    assert processor.paths == [str(path.resolve()) for path in (held, queued, blocker, last)]


@pytest.mark.anyio
async def test_watch_manager_judges_duplicates_for_startup_snapshot_before_waiting_for_queue_space(
    mail: Path, monkeypatch
) -> None:
    held, queued, blocker, imported, last = (
        mail / name
        for name in ("a-held.eml", "b-queued.eml", "c-blocker.eml", "d-imported.eml", "e-last.eml")
    )
    for path in (held, queued, blocker, imported, last):
        _write_eml(path, path.stem)
    clock = _FakeClock()
    release_held = asyncio.Event()
    original_snapshot = WatchManager._snapshot_existing_eml_files

    def snapshot_during_processing(self, directory: Path) -> list[Path]:
        # A file is recorded as processed while the startup snapshot runs.
        self._remember_recent_path(imported)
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
    monkeypatch.setattr(WatchManager, "_snapshot_existing_eml_files", snapshot_during_processing)
    _patch_stability(monkeypatch, fake_wait_for_stable_file)

    processor = _RecordingProcessor()
    manager = WatchManager(
        dedupe_window_seconds=5.0, max_concurrent_checks=1, max_pending_paths=1
    )
    await manager.start(mail, ConvertOptions(), processor)
    try:
        # The worker holds the first file, so the rest of the snapshot waits
        # behind a full queue while the imported file's dedupe window ends.
        clock.now += 10.0
        release_held.set()
        await _wait_for_path(processor, last, timeout=2.0)
    finally:
        await manager.stop()

    assert processor.paths == [str(path.resolve()) for path in (held, queued, blocker, last)]


@pytest.mark.anyio
async def test_watch_manager_changing_file_does_not_starve_stable_file_with_one_worker(
    mail: Path, monkeypatch
) -> None:
    changing = mail / "a-changing.eml"
    stable = mail / "b-stable.eml"
    _write_eml(changing, "changing")
    _write_eml(stable, "stable")
    processor = _RecordingProcessor()
    # The changing file gets a live change during each of its checks until the
    # stable file queued behind it has been submitted.
    files = _ChangingWhileChecked([changing], settled=lambda: str(stable.resolve()) in processor.paths)
    files.install(monkeypatch)

    manager = WatchManager(max_concurrent_checks=1, max_pending_paths=1)
    await manager.start(mail, ConvertOptions(), processor)
    try:
        await processor.wait_for_count(2, timeout=2.0)
    finally:
        await manager.stop()

    assert processor.paths == [str(stable.resolve()), str(changing.resolve())]
    assert files.checks == [changing.name, stable.name, changing.name]


@pytest.mark.anyio
async def test_watch_manager_reschedules_without_deadlock_when_every_worker_holds_a_changing_file(
    mail: Path, monkeypatch
) -> None:
    changing = [mail / "a-changing.eml", mail / "b-changing.eml"]
    stable = [mail / "c-stable.eml", mail / "d-stable.eml"]
    for path in (*changing, *stable):
        _write_eml(path, path.stem)
    processor = _RecordingProcessor()
    stable_paths = {str(path.resolve()) for path in stable}
    files = _ChangingWhileChecked(changing, settled=lambda: stable_paths <= set(processor.paths))
    files.install(monkeypatch)

    # Both workers hold a changing file while the stable files fill the queue,
    # so both failed checks reschedule into a full queue.
    manager = WatchManager(max_concurrent_checks=2, max_pending_paths=2)
    await manager.start(mail, ConvertOptions(), processor)
    try:
        await processor.wait_for_count(4, timeout=2.0)
    finally:
        await manager.stop()

    assert set(processor.paths[:2]) == stable_paths
    assert sorted(processor.paths) == sorted(str(path.resolve()) for path in (*changing, *stable))
    assert sorted(files.checks) == sorted(path.name for path in (*changing, *changing, *stable))


@pytest.mark.anyio
async def test_watch_manager_merges_live_event_for_rescheduled_path(
    mail: Path, monkeypatch
) -> None:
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
    _patch_stability(monkeypatch, fake_wait_for_stable_file)

    processor = _RecordingProcessor()
    # No dedupe window: only the pending set can merge the event. One worker,
    # so files finish in queue order and the last file comes after any other;
    # room in the queue for a second copy, so one would be processed twice.
    manager = WatchManager(
        dedupe_window_seconds=0.0, max_concurrent_checks=1, max_pending_paths=3
    )
    await manager.start(mail, ConvertOptions(), processor)
    try:
        await asyncio.wait_for(events_sent.wait(), timeout=1.0)
        release_blocker.set()
        await _wait_for_path(processor, last, timeout=2.0)
    finally:
        await manager.stop()

    assert processor.paths == [str(path.resolve()) for path in (blocker, changing, last)]
    assert checks == [changing.name, blocker.name, changing.name, last.name]


@pytest.mark.anyio
@pytest.mark.parametrize("shutdown", ["stop", "cancel"])
async def test_watch_manager_shuts_down_cleanly_with_rescheduled_candidates_queued(
    mail: Path, monkeypatch, shutdown: str
) -> None:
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

    _patch_stability(monkeypatch, fake_wait_for_stable_file)

    processor = _RecordingProcessor()
    tasks_before = asyncio.all_tasks()
    manager = WatchManager(max_concurrent_checks=2, max_pending_paths=2)
    await manager.start(mail, ConvertOptions(), processor)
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
    assert processor.paths == []
    assert files.checks == [path.name for path in changing]
    assert manager.status().active is False
    assert manager._task is None
    assert manager._stop_event is None
    leaked = {task for task in asyncio.all_tasks() - tasks_before if not task.done()}
    assert leaked == set()

@pytest.mark.anyio
async def test_watch_skips_appledouble_but_accepts_mail_with_the_same_prefix(mail):
    manager = WatchManager(stable_observations_required=1, stable_poll_interval=0.001)
    manager._status.path = str(mail)
    processor = _NoopProcessor()
    sidecar = mail / "._hello.eml"
    sidecar.write_bytes(b"\x00\x05\x16\x07\x00\x02\x00\x00" + bytes(32))
    message = mail / "._literal.eml"
    message.write_bytes(b"Subject: actual mail\n\nHello")

    assert await manager._process_candidate(sidecar, ConvertOptions(), processor)
    assert manager.status().files_processed == 0
    assert await manager._process_candidate(message, ConvertOptions(), processor)
    assert manager.status().files_processed == 1


@pytest.mark.anyio
async def test_watch_ignores_vanished_appledouble_sidecar_without_recording_failure(
    mail: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dead_letter.backend.watch as watch_mod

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

    real_wait = WatchManager._wait_for_stable_snapshot
    real_is_appledouble = watch_mod._is_appledouble
    real_process = WatchManager._process_candidate

    async def vanishing_wait(self: WatchManager, path: Path):
        snapshot = await real_wait(self, path)
        if snapshot is not None and snapshot[0] == ghost:
            ghost.unlink()
        return snapshot

    def racing_is_appledouble(path: Path) -> bool:
        if path == mid_open:
            raise FileNotFoundError(path)
        if path == swapped:
            raise OSError("Watch candidate changed before reading its header")
        return real_is_appledouble(path)

    async def observed_process(self: WatchManager, candidate: Path, options: ConvertOptions, processor) -> bool:
        try:
            return await real_process(self, candidate, options, processor)
        finally:
            if candidate == ghost:
                ghost_processed.set()
            elif candidate == mid_open:
                mid_open_processed.set()

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)
    monkeypatch.setattr(WatchManager, "_wait_for_stable_snapshot", vanishing_wait)
    monkeypatch.setattr(WatchManager, "_process_candidate", observed_process)
    monkeypatch.setattr(watch_mod, "_is_appledouble", racing_is_appledouble)

    manager = WatchManager(stable_observations_required=1, stable_poll_interval=0.001)
    original_record_failure = manager._record_failure

    def observed_record_failure(path: Path | None, exc: Exception) -> None:
        original_record_failure(path, exc)
        if path == swapped:
            swapped_failed.set()

    manager._record_failure = observed_record_failure  # type: ignore[method-assign]

    await manager.start(mail, ConvertOptions(), _NoopProcessor())
    try:
        # Startup snapshot runs real _is_appledouble on ghost after it vanished before lstat().
        await asyncio.wait_for(ghost_processed.wait(), timeout=2.0)
        status_after_ghost = manager.status()
        assert status_after_ghost.failed_events == 0
        assert status_after_ghost.last_error is None
        assert status_after_ghost.files_detected == 0
        assert status_after_ghost.files_processed == 0

        mid_open.write_bytes(b"Subject: synthetic\n\nBody\n")
        emit_mid_open.set()
        await asyncio.wait_for(mid_open_processed.wait(), timeout=2.0)
        status_after_mid_open = manager.status()
        assert status_after_mid_open.failed_events == 0
        assert status_after_mid_open.last_error is None
        assert status_after_mid_open.files_detected == 0
        assert status_after_mid_open.files_processed == 0

        swapped.write_bytes(b"\x00\x05\x16\x07\x00\x02\x00\x00")
        emit_swapped.set()
        await asyncio.wait_for(swapped_failed.wait(), timeout=2.0)
        status_after_swapped = manager.status()
        assert status_after_swapped.failed_events == 1
        assert status_after_swapped.last_error is not None
        assert status_after_swapped.files_processed == 0
    finally:
        await manager.stop()


@pytest.mark.anyio
async def test_watch_skips_appledouble_symlink_via_dot_underscore_name_on_snapshot_and_live(
    mail: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dead_letter.backend.watch as watch_mod

    metadata = mail / "metadata.eml"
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

    async def observed_process(self: WatchManager, candidate: Path, options: ConvertOptions, processor) -> bool:
        try:
            return await real_process(self, candidate, options, processor)
        finally:
            if candidate == metadata.resolve() and not live_link.exists():
                snapshot_processed.set()
            elif candidate == metadata.resolve():
                live_processed.set()
            elif candidate == real_mail.resolve():
                real_processed.set()

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)
    monkeypatch.setattr(WatchManager, "_process_candidate", observed_process)

    processor = _RecordingProcessor()
    manager = WatchManager(stable_observations_required=1, stable_poll_interval=0.001)
    await manager.start(mail, ConvertOptions(), processor)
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

    assert processor.paths == [str(real_mail.resolve())]
    status = manager.status()
    assert status.files_processed == 1
    assert status.failed_events == 0
    assert status.last_error is None


@pytest.mark.anyio
async def test_watch_ignores_dot_underscore_vanishing_before_stat_in_stability_check(
    mail: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dead_letter.backend.watch as watch_mod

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

    async def observed_process(self: WatchManager, candidate: Path, options: ConvertOptions, processor) -> bool:
        try:
            return await real_process(self, candidate, options, processor)
        finally:
            if candidate == ghost:
                processed.set()

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)
    monkeypatch.setattr(Path, "stat", vanishing_stat)
    monkeypatch.setattr(WatchManager, "_process_candidate", observed_process)

    manager = WatchManager(
        stable_observations_required=2,
        stable_poll_interval=0.005,
        stable_timeout_seconds=0.03,
    )
    await manager.start(mail, ConvertOptions(), _NoopProcessor())
    try:
        await asyncio.wait_for(processed.wait(), timeout=2.0)
    finally:
        await manager.stop()

    status = manager.status()
    assert raised_in_stat is True
    assert status.failed_events == 0
    assert status.last_error is None
    assert status.files_processed == 0


# --- the CLI-facing WatchManager API -----------------------------------------


async def _idle_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
    await stop_event.wait()
    if False:  # pragma: no cover - async generator marker
        yield set()


@pytest.mark.anyio
async def test_start_refuses_unusable_directories_and_stays_idle(mail: Path) -> None:
    regular = mail / "note.eml"
    _write_eml(regular, "note")
    manager = WatchManager()
    for path, error, message in (
        (mail / "missing", FileNotFoundError, "does not exist"),
        (regular, ValueError, "not a directory"),
    ):
        with pytest.raises(error, match=message):
            await manager.start(path, ConvertOptions(), _NoopProcessor())
    for output in (mail, mail.parent):
        with pytest.raises(ValueError, match="output directory"):
            await manager.start(mail, ConvertOptions(), _NoopProcessor(), output_root=output)
    assert manager.status() == WatchStatus()
    await manager.wait()
    await manager.stop()


@pytest.mark.anyio
async def test_nested_output_is_never_ingested_at_startup_or_live(mail: Path, monkeypatch) -> None:
    import dead_letter.backend.watch as watch_mod

    output = mail / "out"
    (output / "bundle").mkdir(parents=True)
    written, startup, live = output / "bundle" / "copy.eml", mail / "startup.eml", mail / "live.eml"
    _write_eml(written, "copy")
    _write_eml(startup, "startup")

    async def fake_awatch(_directory: Path, *, watch_filter, stop_event: asyncio.Event, **_kwargs):
        await processor.wait_for_count(1, timeout=2.0)
        _write_eml(live, "live")
        yield {change for change in ((Change.added, str(written)), (Change.added, str(live))) if watch_filter(*change)}
        await stop_event.wait()

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)
    processor = _RecordingProcessor()
    manager = WatchManager(stable_poll_interval=0.001)
    await manager.start(mail, ConvertOptions(), processor, output_root=output)
    try:
        assert manager.status().output_path == str(output)
        await processor.wait_for_count(2, timeout=2.0)
        await asyncio.sleep(0.05)
        # The unfiltered path is refused as well, should an event slip through.
        assert await manager._process_candidate(written, ConvertOptions(), processor)
    finally:
        await manager.stop()
    assert processor.paths == [str(startup), str(live)]


@pytest.mark.anyio
async def test_without_existing_only_live_files_are_processed(mail: Path, monkeypatch) -> None:
    import dead_letter.backend.watch as watch_mod

    existing, arrival = mail / "existing.eml", mail / "arrival.eml"
    _write_eml(existing, "existing")
    emit = asyncio.Event()

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        await emit.wait()
        yield {(Change.added, str(arrival))}
        await stop_event.wait()

    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)
    processor = _RecordingProcessor()
    manager = WatchManager(stable_poll_interval=0.001)
    await manager.start(mail, ConvertOptions(), processor, include_existing=False)
    try:
        _write_eml(arrival, "arrival")
        emit.set()
        await processor.wait_for_count(1, timeout=2.0)
        await asyncio.sleep(0.05)
    finally:
        await manager.stop()
    assert processor.paths == [str(arrival)]


@pytest.mark.anyio
async def test_unbounded_dedupe_converts_a_file_again_only_when_it_changes(mail: Path, monkeypatch) -> None:
    import dead_letter.backend.watch as watch_mod

    clock = _FakeClock()
    source = mail / "note.eml"
    _write_eml(source, "first")
    versions: list[str] = []
    changed = asyncio.Event()

    class Reader:
        async def process_file(self, path: Path, options: ConvertOptions) -> object:
            versions.append(path.read_text(encoding="utf-8").splitlines()[1])
            changed.set()
            return object()

    async def converted(count: int) -> None:
        async with asyncio.timeout(2):
            while len(versions) < count:
                changed.clear()
                await changed.wait()

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        await converted(1)
        # The source stays in place, so any later event can name it again.
        for _ in range(3):
            clock.now += 86_400
            yield {(Change.modified, str(source))}
            await asyncio.sleep(0.02)
        assert versions == ["Subject: first"]
        _write_eml(source, "modified")
        yield {(Change.modified, str(source))}
        await converted(2)
        replacement = mail / "replacement.tmp"
        _write_eml(replacement, "replaced")
        replacement.replace(source)
        yield {(Change.added, str(source))}
        await converted(3)
        yield {(Change.modified, str(source))}
        await asyncio.sleep(0.02)
        await stop_event.wait()

    async def fake_wait_for_stable_file(self, path: Path) -> Path:
        return path

    monkeypatch.setattr(watch_mod, "monotonic", clock)
    monkeypatch.setattr(watch_mod, "awatch", fake_awatch)
    _patch_stability(monkeypatch, fake_wait_for_stable_file)
    manager = WatchManager(dedupe_window_seconds=None)
    await manager.start(mail, ConvertOptions(), Reader())
    try:
        await converted(3)
        await asyncio.sleep(0.05)
    finally:
        await manager.stop()
    assert versions == ["Subject: first", "Subject: modified", "Subject: replaced"]
    assert manager.status().failed_events == 0


@pytest.mark.anyio
async def test_on_error_receives_each_failure_and_status_is_a_copy(mail: Path, monkeypatch) -> None:
    import dead_letter.backend.watch as watch_mod

    source = mail / "bad.eml"
    _write_eml(source, "bad")
    errors: list[WatchError] = []
    reported = asyncio.Event()

    def on_error(error: WatchError) -> None:
        errors.append(error)
        reported.set()

    class Failing:
        async def process_file(self, path: Path, options: ConvertOptions) -> object:
            raise RuntimeError("boom")

    monkeypatch.setattr(watch_mod, "awatch", _idle_awatch)
    manager = WatchManager(stable_poll_interval=0.001, on_error=on_error)
    await manager.start(mail, ConvertOptions(), Failing())
    try:
        await asyncio.wait_for(reported.wait(), timeout=2.0)
    finally:
        await manager.stop()
    expected = WatchError(path=str(source), code="watch_processing_error", message="boom")
    assert errors == [expected]
    status = manager.status()
    assert (status.files_detected, status.files_processed, status.failed_events) == (1, 0, 1)
    assert status.last_error == expected
    status.failed_events = 99
    assert manager.status().failed_events == 1


@pytest.mark.anyio
async def test_wait_returns_after_request_stop_and_survives_cancellation(mail: Path, monkeypatch) -> None:
    import dead_letter.backend.watch as watch_mod

    monkeypatch.setattr(watch_mod, "awatch", _idle_awatch)
    manager = WatchManager()
    manager.request_stop()  # nothing to stop yet
    await manager.start(mail, ConvertOptions(), _NoopProcessor())
    waiter = asyncio.create_task(manager.wait())
    await asyncio.sleep(0.02)
    assert not waiter.done()
    # Cancelling one waiter must not cancel the session it waits for.
    waiter.cancel()
    await asyncio.gather(waiter, return_exceptions=True)
    assert manager.status().active
    manager.request_stop()
    await asyncio.wait_for(manager.wait(), timeout=2.0)
    assert not manager.status().active
    await manager.stop()


@pytest.mark.parametrize(("kwargs", "message"), [
    ({"dedupe_window_seconds": -1}, "dedupe_window_seconds"),
    ({"max_concurrent_checks": 0}, "max_concurrent_checks"),
    ({"max_concurrent_checks": 4, "max_pending_paths": 3}, "max_pending_paths"),
    ({"max_recent_paths": 0}, "max_recent_paths"),
])
def test_invalid_limits_are_rejected(kwargs: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        WatchManager(**kwargs)
