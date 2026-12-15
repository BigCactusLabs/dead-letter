import asyncio
import os
from pathlib import Path

import pytest
from watchfiles import Change

from dead_letter.backend import watch
from dead_letter.backend.filesystem import FilesystemBrowser
from dead_letter.backend.jobs import JobManager
from dead_letter.backend.watch import WatchManager


@pytest.mark.anyio
async def test_quiet_period_restarts_after_write(tmp_path, monkeypatch):
    candidate = tmp_path / "note.eml"
    candidate.write_bytes(b"Subject: draft\n\nfirst half")
    manager = WatchManager(browser=FilesystemBrowser(root=tmp_path))
    now = 0.0
    changed_at = None
    observations = 0

    async def advance(interval):
        nonlocal now, changed_at, observations
        now += interval
        if changed_at is None and now >= 0.7:
            candidate.write_bytes(b"Subject: done\n\nfirst and second half")
            changed_at = now
        elif changed_at is not None:
            observations += 1

    monkeypatch.setattr(watch, "monotonic", lambda: now)
    monkeypatch.setattr(asyncio, "sleep", advance)
    assert await manager._wait_for_stable_file(candidate) == candidate.resolve()
    assert changed_at is not None
    assert now - changed_at >= 2 - 1e-9
    assert observations >= 2


@pytest.mark.parametrize("origin", ["watch", "upload"])
def test_dedupe_suppresses_only_the_observed_file(tmp_path, origin):
    source = tmp_path / "same.eml"
    source.write_bytes(b"Subject: first\n\nbody")
    manager = WatchManager(browser=FilesystemBrowser(root=tmp_path))
    if origin == "upload":
        manager.suppress_path(source)
    else:
        manager._remember_recent_path(source)
    assert manager._is_recent_duplicate(source)
    assert manager._drop_recent_duplicates([source], watch.monotonic()) == []
    before = source.stat()
    source.rename(tmp_path / "first.eml")
    source.write_bytes(b"Subject: later\n\nbody")
    os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert not manager._is_recent_duplicate(source)
    assert manager._drop_recent_duplicates([source], watch.monotonic()) == [source]


@pytest.mark.anyio
async def test_new_version_arriving_during_submission_is_rechecked(tmp_path, monkeypatch):
    source = tmp_path / "same.eml"
    source.write_bytes(b"Subject: initial\n\nfirst")
    admitted, replaced, submitted = asyncio.Event(), asyncio.Event(), asyncio.Event()
    versions = []

    class Jobs:
        async def create_job(self, request, *, origin):
            versions.append(Path(request.input_path).read_bytes())
            if len(versions) == 1:
                admitted.set()
                await replaced.wait()
            else:
                submitted.set()

    async def events(directory, *, stop_event, **kwargs):
        await admitted.wait()
        source.rename(tmp_path / "saved")
        source.write_bytes(b"Subject: replacement\n\nsecond")
        yield {(Change.added, str(source))}
        replaced.set()
        await stop_event.wait()

    monkeypatch.setattr(watch, "awatch", events)
    manager = WatchManager(browser=FilesystemBrowser(root=tmp_path), stable_poll_interval=0.001)
    await manager.start(str(tmp_path), {}, Jobs())
    try:
        await asyncio.wait_for(submitted.wait(), 1)
    finally:
        await manager.stop()
    assert versions == [b"Subject: initial\n\nfirst", b"Subject: replacement\n\nsecond"]


@pytest.mark.anyio
async def test_watch_ignores_cabinet_and_only_batch_directories_below_root(tmp_path, monkeypatch):
    root = tmp_path / "_batch-user" / "Mail"
    inbox, cabinet = root / "Inbox", root / "Cabinet"
    stage = inbox / "_batch-uploads"
    stage.mkdir(parents=True)
    cabinet.mkdir()
    payload = b"Subject: synthetic\n\nbody"
    for loc in (inbox, stage, cabinet):
        (loc / "startup.eml").write_bytes(payload)
    live = asyncio.Event()
    batch_processed = asyncio.Event()

    async def events(directory, *, watch_filter, stop_event, **kwargs):
        await live.wait()
        changes = {(Change.added, str(loc / "live.eml")) for loc in (inbox, stage, cabinet)}
        yield {change for change in changes if watch_filter(*change)}
        batch_processed.set()
        await stop_event.wait()

    monkeypatch.setattr(watch, "awatch", events)
    jobs = JobManager(inbox_root=inbox, cabinet_root=cabinet)
    manager = WatchManager(browser=FilesystemBrowser(root=root), stable_poll_interval=0.001)
    await manager.start(str(root), {}, jobs)
    try:
        for loc in (inbox, stage, cabinet):
            (loc / "live.eml").write_bytes(payload)
        live.set()
        await asyncio.wait_for(batch_processed.wait(), 1)
        async with asyncio.timeout(2):
            while (inbox / "live.eml").exists() or (inbox / "startup.eml").exists():
                await asyncio.sleep(0.01)
    finally:
        await manager.stop()
    assert manager.status().jobs_created == 2
    assert manager.status().failed_events == 0
    assert manager.status().last_error is None
    for name in ("startup.eml", "live.eml"):
        assert (stage / name).read_bytes() == (cabinet / name).read_bytes() == payload
        assert (cabinet / Path(name).stem / name).read_bytes() == payload


@pytest.mark.parametrize("alias_type", ["symlink", "case"])
def test_live_and_startup_filters_exclude_aliased_cabinet(tmp_path, alias_type):
    mail = tmp_path / "Mail"
    cabinet = mail / "Cabinet"
    existing = cabinet / "kept" / "old.eml"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"Subject: archived\n\nbody")
    inbox = mail / "Inbox"
    inbox.mkdir()
    outside = inbox / "new.eml"
    outside.write_bytes(b"Subject: incoming\n\nbody")
    alias = mail / "cabinet"
    if alias_type == "case":
        if not alias.exists():
            pytest.skip("volume has case-sensitive names")
    else:
        alias = mail / "archive-link"
        try:
            alias.symlink_to(cabinet, target_is_directory=True)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                pytest.skip("creating symlinks requires Windows symlink privileges")
            raise
    manager = WatchManager(browser=FilesystemBrowser(root=mail))
    manager._file_filter = watch._EmlFilter(mail, JobManager(inbox_root=inbox, cabinet_root=alias))
    assert manager._snapshot_existing_eml_files(mail) == [outside.resolve()]
    for file in (existing, alias / "kept" / "old.eml"):
        assert not manager._file_filter(Change.added, str(file))
    assert manager._file_filter(Change.modified, str(outside))


@pytest.mark.anyio
async def test_file_arriving_after_http_import_reuses_its_name(tmp_path, monkeypatch):
    from httpx import ASGITransport, AsyncClient

    from dead_letter.backend.api import create_app

    inbox, cabinet = tmp_path / "Inbox", tmp_path / "Cabinet"
    target = inbox / "note.eml"
    replacement = b"Subject: second\n\nnew message"
    emit = asyncio.Event()

    async def events(directory, *, stop_event, **kwargs):
        await emit.wait()
        yield {(Change.added, str(target))}
        await stop_event.wait()

    monkeypatch.setattr(watch, "awatch", events)
    browser = FilesystemBrowser(root=tmp_path)
    manager = WatchManager(browser=browser, stable_poll_interval=0.001)
    app = create_app(browser=browser, settings_path=tmp_path / "settings.json", watch_manager=manager)
    app.state.settings.save(inbox_path=inbox, cabinet_path=cabinet)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        client.headers["x-dead-letter-csrf"] = (await client.get("/api/session")).json()["csrf_token"]
        assert (await client.post("/api/watch", json={"path": ""})).status_code == 200
        try:
            result = await client.post("/api/import", files={"file": ("note.eml", b"Subject: first\n\nbody")})
            assert result.status_code == 202
            assert (await app.state.job_manager.wait_for_terminal(result.json()["id"])).status == "succeeded"
            target.write_bytes(replacement)
            emit.set()
            async with asyncio.timeout(2):
                while manager.status().latest_job_id is None:
                    await asyncio.sleep(0.005)
            job = await app.state.job_manager.wait_for_terminal(manager.status().latest_job_id)
            assert job.status == "succeeded"
            assert (Path(job.output_location.bundle_path) / "note.eml").read_bytes() == replacement
            assert not target.exists()
        finally:
            await manager.stop()


def test_cabinet_filter_does_not_stat_unreadable_eml_entry(tmp_path, monkeypatch):
    inbox, cabinet = tmp_path / "Inbox", tmp_path / "Cabinet"
    inbox.mkdir()
    cabinet.mkdir()
    candidate = inbox / "note.eml"
    candidate.write_bytes(b"Subject: synthetic\n\nbody")
    file_filter = watch._EmlFilter(inbox, JobManager(inbox_root=inbox, cabinet_root=cabinet))
    stat = Path.stat

    def inaccessible_file(path, *args, **kwargs):
        if path == candidate:
            raise PermissionError(path)
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", inaccessible_file)
    # Stability/admission owns file checks. One unreadable entry must not
    # terminate the Watch event consumer or suppress other candidates.
    assert file_filter(Change.added, str(candidate))
