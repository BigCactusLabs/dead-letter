"""Uploads stream off the loop into private part files and publish safely beside Watch (#317 part 3)."""

from __future__ import annotations

import asyncio
import errno
import threading
from contextlib import suppress
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.datastructures import UploadFile as StarletteUploadFile

import dead_letter.backend.api as api_mod
from dead_letter.backend.api import create_app
from dead_letter.backend.filesystem import FilesystemBrowser
from dead_letter.backend.schemas import JobCreateRequest, JobCreateResponse, OutputLocation
from dead_letter.backend.settings import WorkflowSettings
from dead_letter.backend.watch import WatchManager

from .helpers import csrf_headers

PAYLOAD = b"From: a@example.test\nSubject: hi\n\n" + b"Hello there\n" * 8


class _RecordingJobManager:
    def __init__(self, watcher: object | None = None) -> None:
        self.requests: list[tuple[str, str]] = []
        self.suppressed_at_admission: list[list[str]] = []
        self._watcher = watcher

    async def create_job(self, request: JobCreateRequest, *, origin: str = "manual") -> JobCreateResponse:
        self.requests.append((origin, request.input_path))
        if self._watcher is not None:
            self.suppressed_at_admission.append(list(getattr(self._watcher, "suppressed_paths", [])))
        return JobCreateResponse(
            id=f"job-{len(self.requests)}",
            status="queued",
            output_location=OutputLocation(strategy="cabinet", cabinet_path="/tmp/Cabinet"),
        )


class _PausingReader:
    """Yields its chunks, pausing before the chunk at index pause_at until resumed."""

    def __init__(self, chunks: list[bytes], *, pause_at: int) -> None:
        self._chunks = list(chunks)
        self._pause_at = pause_at
        self._reads = 0
        self.paused = asyncio.Event()
        self.resume = asyncio.Event()

    async def read(self, size: int = -1) -> bytes:
        if self._reads == self._pause_at:
            self.paused.set()
            await self.resume.wait()
        self._reads += 1
        return self._chunks.pop(0) if self._chunks else b""


def _visible_eml(directory: Path) -> list[Path]:
    return sorted(path for path in directory.rglob("*") if path.name.lower().endswith(".eml"))


def _leftovers(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir())


def _pause_upload_reads(monkeypatch: pytest.MonkeyPatch, *, pause_on_call: int) -> tuple[asyncio.Event, asyncio.Event]:
    paused = asyncio.Event()
    resume = asyncio.Event()
    real_read = StarletteUploadFile.read
    calls = 0

    async def pausing_read(self: StarletteUploadFile, size: int = -1) -> bytes:
        nonlocal calls
        calls += 1
        if calls == pause_on_call:
            paused.set()
            await resume.wait()
        return await real_read(self, size)

    monkeypatch.setattr(StarletteUploadFile, "read", pausing_read)
    monkeypatch.setattr(api_mod, "_IMPORT_STREAM_CHUNK_SIZE", 16)
    return paused, resume


async def _app_with_live_watch(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    watcher = WatchManager(
        browser=FilesystemBrowser(root=tmp_path), stable_poll_interval=0.05, stable_observations_required=2,
    )
    manager = _RecordingJobManager()
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path), settings_path=tmp_path / "settings.json",
        manager=manager, watch_manager=watcher, worker_count=1,
    )
    app.state.settings.save(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")
    return app, watcher, manager, inbox


@pytest.mark.anyio
async def test_paused_upload_is_invisible_to_watch_and_completes_as_one_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, watcher, manager, inbox = await _app_with_live_watch(tmp_path)
    paused, resume = _pause_upload_reads(monkeypatch, pause_on_call=3)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        headers = await csrf_headers(client)
        assert (await client.post("/api/watch", headers=headers, json={"path": str(inbox)})).status_code == 200
        try:
            upload = asyncio.create_task(client.post(
                "/api/import", headers=headers, files={"file": ("hello.eml", PAYLOAD, "message/rfc822")},
            ))
            await asyncio.wait_for(paused.wait(), timeout=5)
            # Longer than Watch's debounce plus its stability check.
            await asyncio.sleep(1.0)
            assert manager.requests == []
            assert _visible_eml(inbox) == []
            parts = [name for name in _leftovers(inbox) if name.endswith(".part")]
            assert len(parts) == 1 and parts[0].startswith(".")

            resume.set()
            response = await upload
            assert response.status_code == 202
            await asyncio.sleep(1.0)
        finally:
            await watcher.stop()

    final = inbox / "hello.eml"
    assert response.json()["imported_path"] == str(final.resolve())
    assert final.read_bytes() == PAYLOAD
    assert manager.requests == [("import", str(final.resolve()))]
    assert _leftovers(inbox) == ["hello.eml"]


@pytest.mark.anyio
async def test_cancelled_upload_leaves_no_part_file_and_no_eml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, watcher, manager, inbox = await _app_with_live_watch(tmp_path)
    paused, _resume = _pause_upload_reads(monkeypatch, pause_on_call=3)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        headers = await csrf_headers(client)
        assert (await client.post("/api/watch", headers=headers, json={"path": str(inbox)})).status_code == 200
        try:
            upload = asyncio.create_task(client.post(
                "/api/import", headers=headers, files={"file": ("hello.eml", PAYLOAD, "message/rfc822")},
            ))
            await asyncio.wait_for(paused.wait(), timeout=5)
            upload.cancel()
            with suppress(asyncio.CancelledError):
                await upload
            await asyncio.sleep(0.8)
        finally:
            await watcher.stop()

    assert _leftovers(inbox) == []
    assert manager.requests == []


@pytest.mark.anyio
async def test_cancelled_write_mid_read_removes_part_file(tmp_path: Path) -> None:
    inbox = tmp_path / "Inbox"
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")
    reader = _PausingReader([b"From: a@b\n", b"\nHello\n"], pause_at=1)

    task = asyncio.create_task(api_mod._write_import_file(settings, "hello.eml", reader))
    await asyncio.wait_for(reader.paused.wait(), timeout=5)
    assert _visible_eml(inbox) == []
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert _leftovers(inbox) == []


@pytest.mark.anyio
async def test_cancelled_batch_upload_removes_batch_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    manager = _RecordingJobManager()
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path), settings_path=tmp_path / "settings.json",
        manager=manager, worker_count=1,
    )
    app.state.settings.save(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")
    paused, _resume = _pause_upload_reads(monkeypatch, pause_on_call=3)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        headers = await csrf_headers(client)
        upload = asyncio.create_task(client.post(
            "/api/import-batch", headers=headers,
            files=[("files", ("a.eml", PAYLOAD, "message/rfc822")), ("files", ("b.eml", PAYLOAD, "message/rfc822"))],
        ))
        await asyncio.wait_for(paused.wait(), timeout=5)
        upload.cancel()
        with suppress(asyncio.CancelledError):
            await upload

    assert _leftovers(inbox) == []
    assert manager.requests == []


@pytest.mark.anyio
async def test_upload_chunks_are_written_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop_thread = threading.get_ident()
    writer_threads: list[int] = []
    real_write_chunk = api_mod._write_chunk

    def recording_write_chunk(handle, data):
        writer_threads.append(threading.get_ident())
        return real_write_chunk(handle, data)

    monkeypatch.setattr(api_mod, "_write_chunk", recording_write_chunk)
    inbox = tmp_path / "Inbox"
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")
    reader = _PausingReader([b"From: a@b\n", b"\nHello\n"], pause_at=-1)

    imported = await api_mod._write_import_file(settings, "hello.eml", reader)

    assert imported.read_bytes() == b"From: a@b\n\nHello\n"
    assert len(writer_threads) == 2
    assert loop_thread not in writer_threads


@pytest.mark.anyio
async def test_suppression_precedes_job_admission(tmp_path: Path) -> None:
    from .test_import_api import _StubWatchManager

    inbox = tmp_path / "Inbox"
    watcher = _StubWatchManager(str(inbox.resolve()))
    manager = _RecordingJobManager(watcher)
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path), settings_path=tmp_path / "settings.json",
        manager=manager, watch_manager=watcher, worker_count=1,
    )
    app.state.settings.save(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.post(
            "/api/import", headers=await csrf_headers(client),
            files={"file": ("hello.eml", PAYLOAD, "message/rfc822")},
        )

    assert response.status_code == 202
    imported = str((inbox / "hello.eml").resolve())
    assert manager.suppressed_at_admission == [[imported]]
    assert watcher.suppressed_paths == [imported]


@pytest.mark.anyio
async def test_cancel_between_publish_and_admission_removes_file_and_suppression(tmp_path: Path) -> None:
    from .test_import_api import _StubWatchManager

    inbox = tmp_path / "Inbox"
    watcher = _StubWatchManager(str(inbox.resolve()))
    admitting = asyncio.Event()

    class _HangingJobManager:
        async def create_job(self, request: JobCreateRequest, *, origin: str = "manual") -> JobCreateResponse:
            admitting.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    app = create_app(
        browser=FilesystemBrowser(root=tmp_path), settings_path=tmp_path / "settings.json",
        manager=_HangingJobManager(), watch_manager=watcher, worker_count=1,
    )
    app.state.settings.save(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        headers = await csrf_headers(client)
        upload = asyncio.create_task(client.post(
            "/api/import", headers=headers, files={"file": ("hello.eml", PAYLOAD, "message/rfc822")},
        ))
        await asyncio.wait_for(admitting.wait(), timeout=5)
        assert (inbox / "hello.eml").read_bytes() == PAYLOAD
        upload.cancel()
        with suppress(asyncio.CancelledError):
            await upload

    assert _leftovers(inbox) == []
    assert watcher.suppressed_paths == []


def test_watch_manager_release_suppressed_path(tmp_path: Path) -> None:
    watcher = WatchManager(browser=FilesystemBrowser(root=tmp_path))
    target = tmp_path / "a.eml"

    watcher.suppress_path(target)
    assert watcher._is_recent_duplicate(target.resolve())
    watcher.release_suppressed_path(target)
    assert not watcher._is_recent_duplicate(target.resolve())
    watcher.release_suppressed_path(target)


@pytest.mark.anyio
@pytest.mark.parametrize("code", [errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS])
async def test_publish_falls_back_to_checked_rename_without_hard_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int,
) -> None:
    def no_links(_src: object, _dst: object) -> None:
        raise OSError(code, "hard links unsupported")

    monkeypatch.setattr(api_mod.os, "link", no_links)
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    (inbox / "hello.eml").write_bytes(b"existing")
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")
    published: list[Path] = []

    imported = await api_mod._write_import_file(
        settings, "hello.eml", _PausingReader([b"new ", b"mail"], pause_at=-1), on_publish=published.append,
    )

    assert imported == (inbox / "hello-2.eml").resolve()
    assert imported.read_bytes() == b"new mail"
    assert (inbox / "hello.eml").read_bytes() == b"existing"
    assert published == [imported]
    assert _leftovers(inbox) == ["hello-2.eml", "hello.eml"]


@pytest.mark.anyio
async def test_publish_fails_on_other_link_errors_and_removes_part(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken_link(_src: object, _dst: object) -> None:
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(api_mod.os, "link", broken_link)
    inbox = tmp_path / "Inbox"
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")

    with pytest.raises(OSError, match="I/O error"):
        await api_mod._write_import_file(settings, "hello.eml", _PausingReader([b"mail"], pause_at=-1))

    assert _leftovers(inbox) == []


@pytest.mark.anyio
async def test_import_endpoint_reports_link_failure_as_backend_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken_link(_src: object, _dst: object) -> None:
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(api_mod.os, "link", broken_link)
    inbox = tmp_path / "Inbox"
    manager = _RecordingJobManager()
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path), settings_path=tmp_path / "settings.json",
        manager=manager, worker_count=1,
    )
    app.state.settings.save(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.post(
            "/api/import", headers=await csrf_headers(client),
            files={"file": ("hello.eml", PAYLOAD, "message/rfc822")},
        )

    assert response.status_code == 500
    assert response.json()["errors"][0]["code"] == "backend_error"
    assert _leftovers(inbox) == []
    assert manager.requests == []


@pytest.mark.anyio
async def test_publish_never_replaces_existing_file_and_cleans_part_on_collision_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api_mod, "_MAX_IMPORT_COLLISION_INDEX", 2)
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    (inbox / "hello.eml").write_bytes(b"one")
    (inbox / "hello-2.eml").write_bytes(b"two")
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")

    with pytest.raises(RuntimeError, match="could not find unique filename after 2 attempts"):
        await api_mod._write_import_file(settings, "hello.eml", _PausingReader([b"new"], pause_at=-1))

    assert _leftovers(inbox) == ["hello-2.eml", "hello.eml"]
    assert (inbox / "hello.eml").read_bytes() == b"one"


@pytest.mark.anyio
@pytest.mark.parametrize("code", [errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS])
async def test_fallback_publish_never_replaces_a_file_another_writer_creates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int,
) -> None:
    def no_links(_src: object, _dst: object) -> None:
        raise OSError(code, "hard links unsupported")

    competitor_wrote: list[Path] = []

    def race_then(real):
        def wrapper(src: object, dst: object) -> None:
            # Another process creates the name exclusively just before the move.
            target = Path(dst)
            if target.name.endswith(".eml"):
                try:
                    with open(target, "xb") as handle:
                        handle.write(b"other writer")
                    competitor_wrote.append(target)
                except FileExistsError:
                    pass
            real(src, dst)

        return wrapper

    monkeypatch.setattr(api_mod.os, "link", no_links)
    monkeypatch.setattr(api_mod.os, "rename", race_then(api_mod.os.rename))
    monkeypatch.setattr(api_mod.os, "replace", race_then(api_mod.os.replace))
    inbox = tmp_path / "Inbox"
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")

    imported = await api_mod._write_import_file(
        settings, "hello.eml", _PausingReader([b"new ", b"mail"], pause_at=-1),
    )
    monkeypatch.undo()

    assert imported.read_bytes() == b"new mail"
    for path in competitor_wrote:
        assert path != imported
        assert path.read_bytes() == b"other writer"
    assert not any(name.endswith(".part") for name in _leftovers(inbox))


@pytest.mark.anyio
async def test_fallback_publish_removes_placeholder_when_replace_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_links(_src: object, _dst: object) -> None:
        raise OSError(errno.EPERM, "hard links unsupported")

    def broken_move(_src: object, _dst: object) -> None:
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(api_mod.os, "link", no_links)
    monkeypatch.setattr(api_mod.os, "rename", broken_move)
    monkeypatch.setattr(api_mod.os, "replace", broken_move)
    inbox = tmp_path / "Inbox"
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")

    with pytest.raises(OSError, match="I/O error"):
        await api_mod._write_import_file(settings, "hello.eml", _PausingReader([b"mail"], pause_at=-1))
    monkeypatch.undo()

    assert _leftovers(inbox) == []
