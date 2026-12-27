"""Regression tests for JobManager and FastAPI lifespan shutdown."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import pytest

from dead_letter.backend import jobs as jobs_mod
from dead_letter.backend.api import create_app
from dead_letter.backend.filesystem import FilesystemBrowser
from dead_letter.backend.jobs import JobManager
from dead_letter.backend.schemas import JobCreateRequest, JobOptions
from dead_letter.core.types import BundleResult


@pytest.mark.anyio
async def test_shutdown_all_jobs_awaits_inflight_eml_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    inbox = tmp_path / "Inbox"
    cabinet = tmp_path / "Cabinet"
    inbox.mkdir()
    cabinet.mkdir()
    eml = inbox / "msg.eml"
    eml.write_text("From: a@example.com\nSubject: Hi\n\nBody\n", encoding="utf-8")

    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def slow_convert(path: Path, **_kwargs):
        started.set()
        release.wait(timeout=5.0)
        finished.set()
        return BundleResult(source=path, success=True, dry_run=True), None

    monkeypatch.setattr(jobs_mod, "run_bundle_conversion", slow_convert)
    manager = JobManager(worker_count=1, inbox_root=inbox, cabinet_root=cabinet)
    created = await manager.create_job(
        JobCreateRequest(mode="file", input_path=str(eml), options=JobOptions(dry_run=True)),
    )
    assert await asyncio.to_thread(started.wait, 5.0)

    shutdown_task = asyncio.create_task(manager.shutdown_all_jobs())
    await asyncio.sleep(0.05)
    assert not shutdown_task.done()
    assert not finished.is_set()

    release.set()
    await asyncio.wait_for(shutdown_task, timeout=5.0)
    assert finished.is_set()
    status = await manager.get_job(created.id)
    assert status is not None
    assert status.status in {"cancelled", "succeeded"}


@pytest.mark.anyio
async def test_fastapi_lifespan_calls_shutdown_all_jobs(tmp_path: Path) -> None:
    called = False

    class _ShutdownStubManager(JobManager):
        async def shutdown_all_jobs(self) -> None:
            nonlocal called
            called = True

    manager = _ShutdownStubManager(
        worker_count=1, inbox_root=tmp_path / "Inbox", cabinet_root=tmp_path / "Cabinet",
    )
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path),
        settings_path=tmp_path / "settings.json",
        manager=manager,
        worker_count=1,
    )
    async with app.router.lifespan_context(app):
        pass
    assert called is True
