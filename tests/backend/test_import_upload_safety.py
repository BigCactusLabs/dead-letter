"""Uploads stream off the loop into private part files and publish safely beside Watch (#317 part 3)."""

from __future__ import annotations

import asyncio
import errno
import gc
import os
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.datastructures import UploadFile as StarletteUploadFile

import dead_letter.backend.api as api_mod
from dead_letter.backend._upload_publish import UploadPublishError
from dead_letter.backend.api import create_app
from dead_letter.backend.filesystem import FilesystemBrowser
from dead_letter.backend.schemas import JobCreateRequest, JobCreateResponse, OutputLocation
from dead_letter.backend.settings import WorkflowSettings
from dead_letter.backend.watch import WatchManager

from .helpers import csrf_headers, report_other_hard_link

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
    def is_metadata_sidecar(path: Path) -> bool:
        if sys.platform != "darwin" or not path.name.startswith("._"):
            return False
        # macOS can create AppleDouble metadata for ordinary files on exFAT.
        if not path.with_name(path.name[2:]).exists():
            return False
        with path.open("rb") as handle:
            return handle.read(4) == b"\x00\x05\x16\x07"

    return sorted(path.name for path in directory.iterdir() if not is_metadata_sidecar(path))


def _no_links(code: int) -> Callable[[object, object], None]:
    def no_links(_src: object, _dst: object) -> None:
        raise OSError(code, "hard links unsupported")

    return no_links


def _is_eml(value: object) -> bool:
    return isinstance(value, (str, bytes, os.PathLike)) and os.fsdecode(value).lower().endswith(".eml")


_AUDIT: dict[str, object] = {"hooked": False, "observer": None}


def _dispatch_audit(event: str, args: tuple[Any, ...]) -> None:
    observer = _AUDIT["observer"]
    if callable(observer):
        observer(event, args)


@contextmanager
def _observe_audit(observer: Callable[[str, tuple[Any, ...]], None]) -> Iterator[None]:
    """Run ``observer`` on audit events inside the block, whatever API raises them.

    os.open, open(), os.rename, os.replace and the ctypes no-replace rename all
    raise audit events, so a test can watch or interfere with the publish step
    without depending on how it is implemented. Audit hooks cannot be removed,
    so one dispatcher is installed once and disarmed after each block.
    """
    if not _AUDIT["hooked"]:
        sys.addaudithook(_dispatch_audit)
        _AUDIT["hooked"] = True
    _AUDIT["observer"] = observer
    try:
        yield
    finally:
        _AUDIT["observer"] = None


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
async def test_upload_is_one_job_when_macos_reports_its_part_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, watcher, manager, inbox = await _app_with_live_watch(tmp_path)
    reported = report_other_hard_link(monkeypatch, lambda: list(inbox.glob(".upload-*.part")))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        headers = await csrf_headers(client)
        assert (await client.post("/api/watch", headers=headers, json={"path": str(inbox)})).status_code == 200
        try:
            response = await client.post(
                "/api/import", headers=headers, files={"file": ("hello.eml", PAYLOAD, "message/rfc822")},
            )
            assert response.status_code == 202
            # Longer than Watch's debounce plus its stability check.
            await asyncio.sleep(1.0)
        finally:
            await watcher.stop()
    assert any(name.endswith(".part") for name in reported)
    assert manager.requests == [("import", str((inbox / "hello.eml").resolve()))]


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
async def test_publish_uses_a_hard_link_where_the_filesystem_has_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = tmp_path / ".link-probe"
    probe.touch()
    try:
        os.link(probe, tmp_path / ".link-probe-target")
    except OSError as exc:
        if exc.errno in api_mod._LINK_UNSUPPORTED_ERRNOS:
            pytest.skip(f"test volume has no hard links: {exc}")
        raise

    def not_reached(*_args: object) -> None:
        raise AssertionError("a working hard link needs no fallback")

    monkeypatch.setattr(api_mod, "rename_noreplace", not_reached)
    monkeypatch.setattr(api_mod, "_copy_upload", not_reached)
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    (inbox / "hello.eml").write_bytes(b"existing")
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")

    imported = await api_mod._write_import_file(
        settings, "hello.eml", _PausingReader([b"new ", b"mail"], pause_at=-1),
    )

    assert imported == (inbox / "hello-2.eml").resolve()
    assert imported.read_bytes() == b"new mail"
    assert (inbox / "hello.eml").read_bytes() == b"existing"
    assert _leftovers(inbox) == ["hello-2.eml", "hello.eml"]


@pytest.mark.anyio
@pytest.mark.parametrize("code", [errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS])
@pytest.mark.usefixtures("requires_exclusive_rename")
async def test_publish_falls_back_to_no_replace_rename_without_hard_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int,
) -> None:
    monkeypatch.setattr(api_mod.os, "link", _no_links(code))
    real_rename = api_mod.rename_noreplace
    attempts: list[tuple[str, list[str], bytes]] = []

    def observed_rename(source: Path, target: Path) -> None:
        # What any other process could see in the Inbox at each attempt.
        attempts.append((target.name, _leftovers(target.parent), source.read_bytes()))
        real_rename(source, target)

    def not_reached(*_args: object) -> None:
        raise AssertionError("a working no-replace rename needs no copy")

    monkeypatch.setattr(api_mod, "rename_noreplace", observed_rename)
    monkeypatch.setattr(api_mod, "_copy_upload", not_reached)
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    (inbox / "hello.eml").write_bytes(b"existing")
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")
    published: list[Path] = []

    imported = await api_mod._write_import_file(
        settings, "hello.eml", _PausingReader([b"new ", b"mail"], pause_at=-1), on_publish=published.append,
    )

    # The real rename refused the taken name, then moved the complete part file
    # onto the free one; neither name held anything of this upload beforehand.
    assert [name for name, _, _ in attempts] == ["hello.eml", "hello-2.eml"]
    for _, listing, content in attempts:
        assert len(listing) == 2 and listing[1] == "hello.eml"
        assert listing[0].startswith(".upload-") and listing[0].endswith(".part")
        assert content == b"new mail"
    assert imported == (inbox / "hello-2.eml").resolve()
    assert imported.read_bytes() == b"new mail"
    assert (inbox / "hello.eml").read_bytes() == b"existing"
    assert published == [imported]
    assert _leftovers(inbox) == ["hello-2.eml", "hello.eml"]


@pytest.mark.anyio
@pytest.mark.parametrize("code", [errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS])
@pytest.mark.usefixtures("requires_exclusive_rename")
async def test_link_fallback_puts_nothing_at_the_name_before_the_complete_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int,
) -> None:
    # A server exit at any instant must not leave an empty or partial .eml that
    # Watch would submit on restart: the name may only appear by moving the
    # complete part file onto it, so nothing opens or creates the .eml name.
    monkeypatch.setattr(api_mod.os, "link", _no_links(code))
    inbox = tmp_path / "Inbox"
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")
    opened: list[str] = []
    moves: list[tuple[str, str, bool]] = []

    def observe(event: str, args: tuple[Any, ...]) -> None:
        if event == "open" and _is_eml(args[0]):
            opened.append(os.fsdecode(args[0]))
        elif event == "os.rename" and _is_eml(args[1]):
            target = os.fsdecode(args[1])
            moves.append((Path(os.fsdecode(args[0])).name, Path(target).name, os.path.lexists(target)))

    with _observe_audit(observe):
        imported = await api_mod._write_import_file(
            settings, "hello.eml", _PausingReader([b"new ", b"mail"], pause_at=-1),
        )

    assert opened == []
    assert len(moves) == 1
    source, target, existed = moves[0]
    assert source.startswith(".upload-") and source.endswith(".part")
    assert (target, existed) == ("hello.eml", False)
    assert imported.read_bytes() == b"new mail"
    assert _leftovers(inbox) == ["hello.eml"]


@pytest.mark.anyio
async def test_publish_fails_on_other_link_errors_and_removes_part(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken_link(_src: object, _dst: object) -> None:
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(api_mod, "_ANY_LINK_ERROR_FALLS_BACK", False)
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

    monkeypatch.setattr(api_mod, "_ANY_LINK_ERROR_FALLS_BACK", False)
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
@pytest.mark.parametrize("error", [
    OSError(errno.EINVAL, "Incorrect function"),
    PermissionError(errno.EACCES, "Access is denied"),
], ids=["EINVAL", "EACCES"])
@pytest.mark.usefixtures("requires_exclusive_rename")
async def test_windows_link_errors_fall_back_to_no_replace_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: OSError,
) -> None:
    # CPython on Windows maps a failed CreateHardLinkW to EINVAL or EACCES.
    def windows_link(_src: object, _dst: object) -> None:
        raise error

    def not_reached(*_args: object) -> None:
        raise AssertionError("a working no-replace rename needs no copy")

    monkeypatch.setattr(api_mod, "_ANY_LINK_ERROR_FALLS_BACK", True)
    monkeypatch.setattr(api_mod.os, "link", windows_link)
    monkeypatch.setattr(api_mod, "_copy_upload", not_reached)
    inbox = tmp_path / "Inbox"
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")

    imported = await api_mod._write_import_file(
        settings, "hello.eml", _PausingReader([b"new ", b"mail"], pause_at=-1),
    )

    assert imported == (inbox / "hello.eml").resolve()
    assert imported.read_bytes() == b"new mail"
    assert _leftovers(inbox) == ["hello.eml"]


@pytest.mark.anyio
@pytest.mark.usefixtures("requires_exclusive_rename")
async def test_windows_link_exists_error_moves_to_the_next_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def windows_link(_src: object, dst: object) -> None:
        if os.path.lexists(dst):
            raise FileExistsError(errno.EEXIST, "Cannot create a file when that file already exists")
        raise OSError(errno.EINVAL, "Incorrect function")

    real_rename = api_mod.rename_noreplace
    renamed: list[str] = []

    def observed_rename(source: Path, target: Path) -> None:
        renamed.append(target.name)
        real_rename(source, target)

    monkeypatch.setattr(api_mod, "_ANY_LINK_ERROR_FALLS_BACK", True)
    monkeypatch.setattr(api_mod.os, "link", windows_link)
    monkeypatch.setattr(api_mod, "rename_noreplace", observed_rename)
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    (inbox / "hello.eml").write_bytes(b"existing")
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")

    imported = await api_mod._write_import_file(
        settings, "hello.eml", _PausingReader([b"new ", b"mail"], pause_at=-1),
    )

    # The taken name never reaches the rename step.
    assert renamed == ["hello-2.eml"]
    assert imported == (inbox / "hello-2.eml").resolve()
    assert imported.read_bytes() == b"new mail"
    assert (inbox / "hello.eml").read_bytes() == b"existing"
    assert _leftovers(inbox) == ["hello-2.eml", "hello.eml"]


@pytest.mark.anyio
async def test_posix_link_einval_is_raised(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def einval_link(_src: object, _dst: object) -> None:
        raise OSError(errno.EINVAL, "Invalid argument")

    def not_reached(*_args: object) -> None:
        raise AssertionError("an unexpected link error must not fall back")

    monkeypatch.setattr(api_mod, "_ANY_LINK_ERROR_FALLS_BACK", False)
    monkeypatch.setattr(api_mod.os, "link", einval_link)
    monkeypatch.setattr(api_mod, "rename_noreplace", not_reached)
    inbox = tmp_path / "Inbox"
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")

    with pytest.raises(OSError) as caught:
        await api_mod._write_import_file(settings, "hello.eml", _PausingReader([b"mail"], pause_at=-1))

    assert caught.value.errno == errno.EINVAL
    assert _leftovers(inbox) == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "code",
    [code for code in (getattr(errno, "ENOSPC", None), getattr(errno, "EDQUOT", None)) if code is not None],
)
async def test_windows_link_no_space_error_is_raised_without_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int,
) -> None:
    def full_link(_src: object, _dst: object) -> None:
        raise OSError(code, "No space left")

    def not_reached(*_args: object) -> None:
        raise AssertionError("storage exhaustion on os.link must not fall back")

    monkeypatch.setattr(api_mod, "_ANY_LINK_ERROR_FALLS_BACK", True)
    monkeypatch.setattr(api_mod.os, "link", full_link)
    monkeypatch.setattr(api_mod, "rename_noreplace", not_reached)
    inbox = tmp_path / "Inbox"
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")

    with pytest.raises(OSError) as caught:
        await api_mod._write_import_file(settings, "hello.eml", _PausingReader([b"mail"], pause_at=-1))

    assert caught.value.errno == code
    assert _leftovers(inbox) == []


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
@pytest.mark.usefixtures("requires_exclusive_rename")
async def test_fallback_publish_never_replaces_a_file_another_writer_creates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int,
) -> None:
    monkeypatch.setattr(api_mod.os, "link", _no_links(code))
    taken: list[str] = []

    def take_first_name(event: str, args: tuple[Any, ...]) -> None:
        # Another process writes the name just as the first move starts.
        if event == "os.rename" and _is_eml(args[1]) and not taken:
            target = Path(os.fsdecode(args[1]))
            taken.append(target.name)
            target.write_bytes(b"other writer")

    inbox = tmp_path / "Inbox"
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")

    with _observe_audit(take_first_name):
        imported = await api_mod._write_import_file(
            settings, "hello.eml", _PausingReader([b"new ", b"mail"], pause_at=-1),
        )

    assert taken == ["hello.eml"]
    assert (inbox / "hello.eml").read_bytes() == b"other writer"
    assert imported == (inbox / "hello-2.eml").resolve()
    assert imported.read_bytes() == b"new mail"
    assert _leftovers(inbox) == ["hello-2.eml", "hello.eml"]


@pytest.mark.anyio
async def test_failed_fallback_move_never_removes_a_file_at_the_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api_mod.os, "link", _no_links(errno.EPERM))

    def take_name_then_fail(part: Path, target: Path) -> None:
        target.write_bytes(b"other writer")
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(api_mod, "rename_noreplace", take_name_then_fail)
    inbox = tmp_path / "Inbox"
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")

    with pytest.raises(OSError, match="I/O error"):
        await api_mod._write_import_file(settings, "hello.eml", _PausingReader([b"mail"], pause_at=-1))

    assert _leftovers(inbox) == ["hello.eml"]
    assert (inbox / "hello.eml").read_bytes() == b"other writer"


def _no_exclusive_rename(failure: str) -> Callable[[Path, Path], None]:
    def no_exclusive_rename(_source: Path, _target: Path) -> None:
        # Fails whether or not the name is taken, so the copy's own exclusive
        # create is what keeps an existing file.
        if failure == "unavailable":
            raise api_mod.NoReplaceRenameUnavailable("Atomic no-replace rename is unavailable")
        code = getattr(errno, failure)
        raise OSError(code, os.strerror(code))

    return no_exclusive_rename


# The no-replace rename is missing (no symbol, other platform) or the filesystem
# rejects its flag: EINVAL on Linux, ENOTSUP from macOS FAT and exFAT, ENOSYS
# from a kernel without renameat2.
NO_EXCLUSIVE_RENAME = ["unavailable", "EINVAL", "ENOTSUP", "EOPNOTSUPP", "ENOSYS"]


@pytest.mark.anyio
@pytest.mark.parametrize("failure", NO_EXCLUSIVE_RENAME)
async def test_publish_copies_into_an_exclusive_name_without_link_or_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    monkeypatch.setattr(api_mod.os, "link", _no_links(errno.ENOTSUP))
    monkeypatch.setattr(api_mod, "rename_noreplace", _no_exclusive_rename(failure))
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    (inbox / "hello.eml").write_bytes(b"existing")
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")
    published: list[tuple[Path, bytes]] = []

    imported = await api_mod._write_import_file(
        settings, "hello.eml", _PausingReader([b"new ", b"mail"], pause_at=-1),
        on_publish=lambda path: published.append((path, path.read_bytes())),
    )

    assert imported == (inbox / "hello-2.eml").resolve()
    assert published == [(imported, b"new mail")]
    assert (inbox / "hello.eml").read_bytes() == b"existing"
    assert _leftovers(inbox) == ["hello-2.eml", "hello.eml"]


@pytest.mark.anyio
async def test_copy_fallback_never_replaces_a_file_another_writer_creates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api_mod.os, "link", _no_links(errno.ENOTSUP))
    monkeypatch.setattr(api_mod, "rename_noreplace", _no_exclusive_rename("ENOTSUP"))
    taken: list[str] = []

    def take_first_name(event: str, args: tuple[Any, ...]) -> None:
        # Another process creates the name just before the exclusive create.
        if event == "open" and _is_eml(args[0]) and not taken:
            target = Path(os.fsdecode(args[0]))
            taken.append(target.name)
            with open(target, "xb") as handle:
                handle.write(b"other writer")

    inbox = tmp_path / "Inbox"
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")

    with _observe_audit(take_first_name):
        imported = await api_mod._write_import_file(
            settings, "hello.eml", _PausingReader([b"new ", b"mail"], pause_at=-1),
        )

    assert taken == ["hello.eml"]
    assert (inbox / "hello.eml").read_bytes() == b"other writer"
    assert imported == (inbox / "hello-2.eml").resolve()
    assert imported.read_bytes() == b"new mail"
    assert _leftovers(inbox) == ["hello-2.eml", "hello.eml"]


@pytest.mark.anyio
@pytest.mark.parametrize("swapped", [
    False,
    pytest.param(True, marks=pytest.mark.skipif(
        os.name == "nt", reason="Windows cannot replace a file that is open for writing",
    )),
])
async def test_failed_copy_reports_and_keeps_the_uncertain_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, swapped: bool,
) -> None:
    monkeypatch.setattr(api_mod.os, "link", _no_links(errno.ENOTSUP))
    monkeypatch.setattr(api_mod, "rename_noreplace", _no_exclusive_rename("ENOTSUP"))
    inbox = tmp_path / "Inbox"

    def copy_then_fail(source, target, *args: object) -> None:
        target.write(source.read(4))
        target.flush()
        if swapped:
            # Another process replaces the name with its own file mid-copy.
            other = inbox / "other.tmp"
            other.write_bytes(b"other writer")
            os.replace(other, inbox / "hello.eml")
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(api_mod.shutil, "copyfileobj", copy_then_fail)
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")

    expected_pattern = (
        r"hello\.eml.*replaced by another file.*I/O error"
        if swapped
        else r"partial file retained at .*I/O error"
    )
    with pytest.raises(UploadPublishError, match=expected_pattern) as caught:
        await api_mod._write_import_file(settings, "hello.eml", _PausingReader([b"new ", b"mail"], pause_at=-1))

    if swapped:
        assert caught.value.retained_path is None
        assert caught.value.state == "replaced"
        assert _leftovers(inbox) == ["hello.eml"]
        assert (inbox / "hello.eml").read_bytes() == b"other writer"
    else:
        assert _visible_eml(inbox) == []
        leftovers = _leftovers(inbox)
        assert len(leftovers) == 1
        assert leftovers[0].startswith(".upload-partial-") and leftovers[0].endswith(".partial")
        partial = (inbox / leftovers[0]).resolve()
        assert caught.value.state == "quarantined"
        assert caught.value.retained_path == partial
        assert partial.read_bytes() == b"new "



@pytest.mark.anyio
async def test_import_endpoint_publishes_by_copy_without_link_or_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api_mod.os, "link", _no_links(errno.ENOTSUP))
    monkeypatch.setattr(api_mod, "rename_noreplace", _no_exclusive_rename("ENOTSUP"))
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

    assert response.status_code == 202
    assert (inbox / "hello.eml").read_bytes() == PAYLOAD
    assert _leftovers(inbox) == ["hello.eml"]
    assert manager.requests == [("import", str((inbox / "hello.eml").resolve()))]


@pytest.mark.anyio
@pytest.mark.parametrize("cancel", [False, True])
async def test_copy_worker_keeps_watch_reservation_until_close(tmp_path, monkeypatch, cancel):
    monkeypatch.setattr(api_mod.os, "link", _no_links(errno.ENOTSUP))
    monkeypatch.setattr(api_mod, "rename_noreplace", _no_exclusive_rename("ENOTSUP"))
    started = asyncio.Event()
    resume = threading.Event()
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    real_copy = api_mod.shutil.copyfileobj

    def paused_copy(source, target, length):
        assert threading.get_ident() != loop_thread
        loop.call_soon_threadsafe(started.set)
        assert resume.wait(10)
        real_copy(source, target, length)

    monkeypatch.setattr(api_mod.shutil, "copyfileobj", paused_copy)
    browser = FilesystemBrowser(root=tmp_path)
    watcher = WatchManager(browser=browser)
    manager = _RecordingJobManager()
    app = create_app(browser=browser, manager=manager, watch_manager=watcher,
                     settings_path=tmp_path / "settings.json", worker_count=1)
    inbox = tmp_path / "Inbox"
    candidate = inbox.resolve() / "hello.eml"
    app.state.settings.save(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        upload = asyncio.create_task(client.post(
            "/api/import", headers=await csrf_headers(client),
            files={"file": ("hello.eml", PAYLOAD, "message/rfc822")},
        ))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            assert candidate.is_file()
            if cancel:
                for _ in range(2):
                    upload.cancel()
                    await asyncio.sleep(0)
            # Even a batch arriving beyond the normal dedupe window is covered.
            assert watcher._drop_recent_duplicates([candidate], float("inf")) == []
            assert watcher._is_recent_duplicate(candidate)
            assert not upload.done()
        finally:
            resume.set()
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await upload
            assert manager.requests == []
            assert _visible_eml(inbox) == []
            leftovers = _leftovers(inbox)
            assert len(leftovers) == 1
            assert leftovers[0].startswith(".upload-partial-") and leftovers[0].endswith(".partial")
            assert (inbox / leftovers[0]).read_bytes() == PAYLOAD
        else:
            assert (await upload).status_code == 202
            assert manager.requests == [("import", str(candidate))]
            assert candidate.read_bytes() == PAYLOAD
            assert _leftovers(inbox) == ["hello.eml"]

    assert watcher._drop_recent_duplicates([candidate], float("inf")) == [candidate]


@pytest.mark.anyio
async def test_close_error_reports_retained_copy_without_retry(tmp_path, monkeypatch):
    import dead_letter.backend._upload_publish as publish_mod

    monkeypatch.setattr(api_mod.os, "link", _no_links(errno.ENOTSUP))
    monkeypatch.setattr(api_mod, "rename_noreplace", _no_exclusive_rename("ENOTSUP"))
    inbox = tmp_path / "Inbox"
    candidate = inbox.resolve() / "hello.eml"
    closes = []

    class DelayedError:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            return self

        def write(self, data):
            return self.handle.write(data)

        def __exit__(self, *exc):
            self.handle.close()
            closes.append(True)
            raise OSError(errno.EIO, "delayed write error")

    real_open_exclusive = publish_mod.open_exclusive_private

    def delayed_open(path: Path):
        handle = real_open_exclusive(path)
        return DelayedError(handle) if path == candidate else handle

    monkeypatch.setattr(publish_mod, "open_exclusive_private", delayed_open)
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")
    published = []
    with pytest.raises(OSError, match=r"hello\.eml.*delayed write error"):
        await api_mod._write_import_file(
            settings, "hello.eml", _PausingReader([b"mail"], pause_at=-1), on_publish=published.append,
        )

    assert closes == [True]
    assert published == []
    assert _leftovers(inbox) == ["hello.eml"]

def test_overlapping_upload_reservations_survive_first_release(tmp_path):
    candidate = tmp_path / "same.eml"
    watcher = WatchManager(browser=FilesystemBrowser(root=tmp_path))
    # A writer can move the first file away, freeing its name for a second upload.
    with watcher.reserve_upload(candidate):
        with watcher.reserve_upload(candidate):
            assert watcher._is_recent_duplicate(candidate)
        assert watcher._drop_recent_duplicates([candidate], float("inf")) == []
    assert watcher._drop_recent_duplicates([candidate], float("inf")) == [candidate]


@pytest.mark.anyio
async def test_dangling_symlink_reserves_its_upload_name(tmp_path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    missing = tmp_path / "missing.eml"
    try:
        (inbox / "hello.eml").symlink_to(missing)
    except OSError as exc:
        if exc.errno in {errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EPERM} or getattr(exc, "winerror", None) == 1314:
            pytest.skip(f"cannot create a symlink on this test volume: {exc}")
        raise
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")
    imported = await api_mod._write_import_file(settings, "hello.eml", _PausingReader([b"mail"], pause_at=-1))

    assert imported == inbox.resolve() / "hello-2.eml"
    assert imported.read_bytes() == b"mail"
    assert (inbox / "hello.eml").is_symlink()
    assert not missing.exists()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "code",
    [
        code
        for name in ("EMLINK", "EXDEV", "EACCES")
        if (code := getattr(errno, name, None)) is not None
    ],
)
@pytest.mark.usefixtures("requires_exclusive_rename")
async def test_posix_widened_link_errors_fall_back_to_no_replace_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int,
) -> None:
    monkeypatch.setattr(api_mod, "_ANY_LINK_ERROR_FALLS_BACK", False)
    monkeypatch.setattr(api_mod.os, "link", _no_links(code))
    monkeypatch.setattr(api_mod, "_copy_upload", lambda *_args: (_ for _ in ()).throw(AssertionError("no copy")))
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    (inbox / "hello.eml").write_bytes(b"existing")
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")

    imported = await api_mod._write_import_file(
        settings, "hello.eml", _PausingReader([b"new ", b"mail"], pause_at=-1),
    )

    assert imported == (inbox / "hello-2.eml").resolve()
    assert imported.read_bytes() == b"new mail"
    assert (inbox / "hello.eml").read_bytes() == b"existing"
    assert _leftovers(inbox) == ["hello-2.eml", "hello.eml"]


@pytest.mark.anyio
@pytest.mark.usefixtures("requires_exclusive_rename")
async def test_posix_link_file_exists_retries_without_fallback_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def link_exists(_src: object, dst: object) -> None:
        if Path(dst).name == "hello.eml":
            raise FileExistsError(errno.EEXIST, "exists")
        raise OSError(errno.EMLINK, "too many links")

    real_rename = api_mod.rename_noreplace
    renamed: list[str] = []

    def observed_rename(src: Path, dst: Path) -> None:
        renamed.append(dst.name)
        real_rename(src, dst)

    monkeypatch.setattr(api_mod, "_ANY_LINK_ERROR_FALLS_BACK", False)
    monkeypatch.setattr(api_mod.os, "link", link_exists)
    monkeypatch.setattr(api_mod, "rename_noreplace", observed_rename)
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    (inbox / "hello.eml").write_bytes(b"existing")
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")

    imported = await api_mod._write_import_file(
        settings, "hello.eml", _PausingReader([b"new ", b"mail"], pause_at=-1),
    )

    assert renamed == ["hello-2.eml"]
    assert imported == (inbox / "hello-2.eml").resolve()
    assert _leftovers(inbox) == ["hello-2.eml", "hello.eml"]


@pytest.mark.anyio
async def test_close_error_with_fileno_quarantines_partial_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dead_letter.backend._upload_publish as publish_mod

    monkeypatch.setattr(api_mod.os, "link", _no_links(errno.ENOTSUP))
    monkeypatch.setattr(api_mod, "rename_noreplace", _no_exclusive_rename("ENOTSUP"))
    inbox = tmp_path / "Inbox"
    candidate = inbox.resolve() / "hello.eml"

    class DelayedErrorWithFileno:
        def __init__(self, handle) -> None:
            self.handle = handle

        def __enter__(self):
            return self

        def fileno(self) -> int:
            return self.handle.fileno()

        def write(self, data):
            return self.handle.write(data)

        def __exit__(self, *exc):
            self.handle.close()
            raise OSError(errno.EIO, "delayed write error")

    real_open_exclusive = publish_mod.open_exclusive_private

    def delayed_open(path: Path):
        handle = real_open_exclusive(path)
        return DelayedErrorWithFileno(handle) if path == candidate else handle

    monkeypatch.setattr(publish_mod, "open_exclusive_private", delayed_open)
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")

    with pytest.raises(UploadPublishError, match=r"delayed write error") as caught:
        await api_mod._write_import_file(settings, "hello.eml", _PausingReader([b"mail"], pause_at=-1))

    assert _visible_eml(inbox) == []
    leftovers = _leftovers(inbox)
    assert len(leftovers) == 1
    assert leftovers[0].startswith(".upload-partial-") and leftovers[0].endswith(".partial")
    partial = (inbox / leftovers[0]).resolve()
    assert caught.value.retained_path == partial
    assert partial.read_bytes() == b"mail"


@pytest.mark.anyio
async def test_cancelled_fallback_copy_that_fails_raises_cancelled_with_cause_and_no_loop_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api_mod.os, "link", _no_links(errno.ENOTSUP))
    monkeypatch.setattr(api_mod, "rename_noreplace", _no_exclusive_rename("ENOTSUP"))
    started = asyncio.Event()
    resume = threading.Event()
    loop = asyncio.get_running_loop()
    loop_errors: list[dict[str, Any]] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: loop_errors.append(context))

    def paused_failing_copy(source, target, *args: object) -> None:
        loop.call_soon_threadsafe(started.set)
        assert resume.wait(10)
        target.write(source.read(4))
        target.flush()
        raise OSError(errno.EIO, "disk failed mid-copy")

    monkeypatch.setattr(api_mod.shutil, "copyfileobj", paused_failing_copy)
    inbox = tmp_path / "Inbox"
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")

    try:
        direct = asyncio.create_task(
            api_mod._write_import_file(settings, "hello.eml", _PausingReader([PAYLOAD], pause_at=-1))
        )
        await asyncio.wait_for(started.wait(), timeout=5)
        direct.cancel()
        await asyncio.sleep(0)
        resume.set()
        with pytest.raises(asyncio.CancelledError) as caught:
            await direct
        await asyncio.sleep(0)
        gc.collect()
    finally:
        loop.set_exception_handler(previous_handler)

    assert isinstance(caught.value.__cause__, OSError)
    assert caught.value.__cause__.errno == errno.EIO
    assert loop_errors == []
    assert _visible_eml(inbox) == []
    leftovers = _leftovers(inbox)
    assert len(leftovers) == 1
    assert leftovers[0].startswith(".upload-partial-") and leftovers[0].endswith(".partial")
    assert (inbox / leftovers[0]).read_bytes() == PAYLOAD[:4]


@pytest.mark.anyio
async def test_import_endpoint_cancelled_fallback_copy_that_fails_is_cancelled_not_500(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api_mod.os, "link", _no_links(errno.ENOTSUP))
    monkeypatch.setattr(api_mod, "rename_noreplace", _no_exclusive_rename("ENOTSUP"))
    started = asyncio.Event()
    resume = threading.Event()
    loop = asyncio.get_running_loop()
    loop_errors: list[dict[str, Any]] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: loop_errors.append(context))

    def paused_failing_copy(source, target, *args: object) -> None:
        loop.call_soon_threadsafe(started.set)
        assert resume.wait(10)
        target.write(source.read(4))
        target.flush()
        raise OSError(errno.EIO, "disk failed mid-copy")

    monkeypatch.setattr(api_mod.shutil, "copyfileobj", paused_failing_copy)
    manager = _RecordingJobManager()
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path),
        settings_path=tmp_path / "settings.json",
        manager=manager,
        worker_count=1,
    )
    inbox = tmp_path / "Inbox"
    app.state.settings.save(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
            upload = asyncio.create_task(client.post(
                "/api/import",
                headers=await csrf_headers(client),
                files={"file": ("hello.eml", PAYLOAD, "message/rfc822")},
            ))
            await asyncio.wait_for(started.wait(), timeout=5)
            upload.cancel()
            await asyncio.sleep(0)
            resume.set()
            with pytest.raises(asyncio.CancelledError):
                await upload
        await asyncio.sleep(0)
        gc.collect()
    finally:
        loop.set_exception_handler(previous_handler)

    assert loop_errors == []
    assert manager.requests == []
    assert _visible_eml(inbox) == []
    leftovers = _leftovers(inbox)
    assert len(leftovers) == 1
    assert leftovers[0].startswith(".upload-partial-") and leftovers[0].endswith(".partial")
    assert (inbox / leftovers[0]).read_bytes() == PAYLOAD[:4]


@pytest.mark.anyio
@pytest.mark.skipif(os.name == "nt", reason="Windows cannot replace a file that is open for writing")
async def test_cancelled_fallback_copy_preserves_swapped_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api_mod.os, "link", _no_links(errno.ENOTSUP))
    monkeypatch.setattr(api_mod, "rename_noreplace", _no_exclusive_rename("ENOTSUP"))
    started = asyncio.Event()
    resume = threading.Event()
    loop = asyncio.get_running_loop()
    inbox = tmp_path / "Inbox"
    real_copy = api_mod.shutil.copyfileobj

    def paused_copy(source, target, length) -> None:
        loop.call_soon_threadsafe(started.set)
        assert resume.wait(10)
        real_copy(source, target, length)

    monkeypatch.setattr(api_mod.shutil, "copyfileobj", paused_copy)
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")
    task = asyncio.create_task(
        api_mod._write_import_file(settings, "hello.eml", _PausingReader([b"new ", b"mail"], pause_at=-1))
    )
    await asyncio.wait_for(started.wait(), timeout=5)
    other = inbox / "other.tmp"
    other.write_bytes(b"other writer")
    os.replace(other, inbox / "hello.eml")
    task.cancel()
    await asyncio.sleep(0)
    resume.set()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert _leftovers(inbox) == ["hello.eml"]
    assert (inbox / "hello.eml").read_bytes() == b"other writer"


@pytest.mark.anyio
async def test_import_endpoint_quarantines_failed_copy_and_reports_partial_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api_mod.os, "link", _no_links(errno.ENOTSUP))
    monkeypatch.setattr(api_mod, "rename_noreplace", _no_exclusive_rename("ENOTSUP"))

    def failing_copy(source, target, *args: object) -> None:
        target.write(source.read(4))
        target.flush()
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(api_mod.shutil, "copyfileobj", failing_copy)
    inbox = tmp_path / "Inbox"
    manager = _RecordingJobManager()
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path),
        settings_path=tmp_path / "settings.json",
        manager=manager,
        worker_count=1,
    )
    app.state.settings.save(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.post(
            "/api/import",
            headers=await csrf_headers(client),
            files={"file": ("hello.eml", PAYLOAD, "message/rfc822")},
        )

    assert response.status_code == 500
    error = response.json()["errors"][0]
    assert error["code"] == "backend_error"
    assert _visible_eml(inbox) == []
    leftovers = _leftovers(inbox)
    assert len(leftovers) == 1
    assert leftovers[0].startswith(".upload-partial-") and leftovers[0].endswith(".partial")
    assert str((inbox / leftovers[0]).resolve()) in error["message"]
    assert manager.requests == []


@pytest.mark.anyio
@pytest.mark.skipif(os.name == "nt", reason="Windows cannot replace a file that is open for writing")
async def test_import_endpoint_rejects_when_fallback_copy_replaced_mid_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api_mod.os, "link", _no_links(errno.ENOTSUP))
    monkeypatch.setattr(api_mod, "rename_noreplace", _no_exclusive_rename("ENOTSUP"))
    inbox = tmp_path / "Inbox"
    real_copy = api_mod.shutil.copyfileobj

    def copy_then_swap(source, target, length) -> None:
        real_copy(source, target, length)
        target.flush()
        other = inbox / "other.tmp"
        other.write_bytes(b"other writer")
        os.replace(other, inbox / "hello.eml")

    monkeypatch.setattr(api_mod.shutil, "copyfileobj", copy_then_swap)
    manager = _RecordingJobManager()
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path),
        settings_path=tmp_path / "settings.json",
        manager=manager,
        worker_count=1,
    )
    app.state.settings.save(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.post(
            "/api/import",
            headers=await csrf_headers(client),
            files={"file": ("hello.eml", PAYLOAD, "message/rfc822")},
        )

    assert response.status_code == 500
    error = response.json()["errors"][0]
    assert error["code"] == "backend_error"
    assert "replaced during copy and left untouched" in error["message"]
    assert manager.requests == []
    assert _leftovers(inbox) == ["hello.eml"]
    assert (inbox / "hello.eml").read_bytes() == b"other writer"


@pytest.mark.anyio
async def test_long_filename_quarantine_stays_within_name_max(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api_mod.os, "link", _no_links(errno.ENOTSUP))
    monkeypatch.setattr(api_mod, "rename_noreplace", _no_exclusive_rename("ENOTSUP"))

    def failing_copy(source, target, *args: object) -> None:
        target.write(source.read(4))
        target.flush()
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(api_mod.shutil, "copyfileobj", failing_copy)
    inbox = tmp_path / "Inbox"
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")
    long_name = ("a" * 216) + ".eml"
    assert len(long_name) == 220

    with pytest.raises(UploadPublishError) as caught:
        await api_mod._write_import_file(settings, long_name, _PausingReader([PAYLOAD], pause_at=-1))

    assert _visible_eml(inbox) == []
    leftovers = _leftovers(inbox)
    assert len(leftovers) == 1
    assert leftovers[0].startswith(".upload-partial-") and leftovers[0].endswith(".partial")
    assert len(leftovers[0]) <= 255
    assert caught.value.state == "quarantined"
    assert caught.value.retained_path == (inbox / leftovers[0]).resolve()


@pytest.mark.anyio
async def test_preexisting_part_collision_is_not_deleted_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    inbox = tmp_path / "Inbox"
    inbox.mkdir(parents=True)
    fixed_hex = "a" * 32
    preexisting = inbox / f".upload-{fixed_hex}.part"
    preexisting.write_bytes(b"preexisting part")
    monkeypatch.setattr(api_mod, "uuid4", lambda: type("_UUID", (), {"hex": fixed_hex})())
    manager = _RecordingJobManager()
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path),
        settings_path=tmp_path / "settings.json",
        manager=manager,
        worker_count=1,
    )
    app.state.settings.save(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.post(
            "/api/import",
            headers=await csrf_headers(client),
            files={"file": ("hello.eml", PAYLOAD, "message/rfc822")},
        )

    assert response.status_code == 500
    assert response.json()["errors"][0]["code"] == "backend_error"
    assert manager.requests == []
    assert preexisting.read_bytes() == b"preexisting part"
    assert _leftovers(inbox) == [preexisting.name]


@pytest.mark.anyio
@pytest.mark.parametrize("zero_inode", [False, True])
@pytest.mark.usefixtures("requires_exclusive_rename")
async def test_recreated_part_after_rename_noreplace_is_not_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, zero_inode: bool,
) -> None:
    monkeypatch.setattr(api_mod.os, "link", _no_links(errno.ENOTSUP))
    if zero_inode:
        monkeypatch.setattr(api_mod._upload_publish, "fd_identity", lambda _target: None)
        monkeypatch.setattr(api_mod._upload_publish, "stat_identity", lambda _path: None)
    real_rename = api_mod.rename_noreplace
    recreated: list[Path] = []

    def rename_and_recreate(source: Path, target: Path) -> None:
        real_rename(source, target)
        source.write_bytes(b"recreated part")
        recreated.append(source)

    monkeypatch.setattr(api_mod, "rename_noreplace", rename_and_recreate)
    inbox = tmp_path / "Inbox"
    manager = _RecordingJobManager()
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path),
        settings_path=tmp_path / "settings.json",
        manager=manager,
        worker_count=1,
    )
    app.state.settings.save(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.post(
            "/api/import",
            headers=await csrf_headers(client),
            files={"file": ("hello.eml", PAYLOAD, "message/rfc822")},
        )

    assert response.status_code == 202
    assert len(recreated) == 1
    assert recreated[0].read_bytes() == b"recreated part"
    assert (inbox / "hello.eml").read_bytes() == PAYLOAD


@pytest.mark.anyio
@pytest.mark.parametrize("failure_point", ["run_in_executor", "reserve_copy"])
async def test_pre_worker_failure_closes_target_and_quarantines_empty_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_point: str,
) -> None:
    import dead_letter.backend._upload_publish as publish_mod

    monkeypatch.setattr(api_mod.os, "link", _no_links(errno.ENOTSUP))
    monkeypatch.setattr(api_mod, "rename_noreplace", _no_exclusive_rename("ENOTSUP"))
    inbox = tmp_path / "Inbox"
    inbox.mkdir(parents=True)
    candidate = inbox.resolve() / "hello.eml"
    real_open_exclusive = publish_mod.open_exclusive_private
    opened_targets: list[Any] = []

    def spy_open(path: Path):
        handle = real_open_exclusive(path)
        if path == candidate:
            opened_targets.append(handle)
        return handle

    monkeypatch.setattr(publish_mod, "open_exclusive_private", spy_open)

    if failure_point == "run_in_executor":
        loop = asyncio.get_running_loop()
        real_run_in_executor = loop.run_in_executor

        def failing_run_in_executor(*args: object, **kwargs: object):
            if opened_targets:
                raise RuntimeError("cannot schedule new futures after shutdown")
            return real_run_in_executor(*args, **kwargs)

        monkeypatch.setattr(loop, "run_in_executor", failing_run_in_executor)
        reserve_copy = None
        expected_msg = "cannot schedule new futures after shutdown"
    else:
        @contextmanager
        def failing_reserve(_path: Path) -> Iterator[None]:
            raise RuntimeError("reserve failed")
            yield  # pragma: no cover

        reserve_copy = failing_reserve
        expected_msg = "reserve failed"

    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")

    with pytest.raises(RuntimeError, match=expected_msg):
        await api_mod._write_import_file(
            settings,
            "hello.eml",
            _PausingReader([PAYLOAD], pause_at=-1),
            reserve_copy=reserve_copy,
        )

    assert len(opened_targets) == 1
    assert opened_targets[0].closed is True
    assert _visible_eml(inbox) == []
    leftovers = _leftovers(inbox)
    assert len(leftovers) == 1
    assert leftovers[0].startswith(".upload-partial-") and leftovers[0].endswith(".partial")
    assert (inbox / leftovers[0]).read_bytes() == b""
    assert hasattr(publish_mod, "publish_upload")


@pytest.mark.anyio
async def test_sync_true_honors_fsync_with_patched_copyfileobj_and_custom_copy_fn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dead_letter.backend._upload_publish as publish_mod

    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    part = inbox / ".upload-test.part"
    part.write_bytes(PAYLOAD)
    fsync_inodes: list[int] = []
    real_fsync = os.fsync

    def spy_fsync(fd: int) -> None:
        fsync_inodes.append(os.fstat(fd).st_ino)
        real_fsync(fd)

    monkeypatch.setattr(publish_mod.os, "fsync", spy_fsync)
    monkeypatch.setattr(publish_mod.shutil, "copyfileobj", lambda src, dst, _n: dst.write(src.read()))

    published_a = await publish_mod.publish_upload(
        part,
        lambda i: inbox / f"a-{i}.eml",
        sync=True,
        link_fn=_no_links(errno.ENOTSUP),
        rename_fn=_no_exclusive_rename("ENOTSUP"),
    )
    assert published_a.path.stat().st_ino in fsync_inodes
    assert published_a.path.read_bytes() == PAYLOAD

    def custom_copy(src: Path, dst) -> None:
        with dst:
            dst.write(src.read_bytes())

    published_b = await publish_mod.publish_upload(
        part,
        lambda i: inbox / f"b-{i}.eml",
        sync=True,
        link_fn=_no_links(errno.ENOTSUP),
        rename_fn=_no_exclusive_rename("ENOTSUP"),
        copy_fn=custom_copy,
    )
    assert published_b.path.stat().st_ino in fsync_inodes
    assert published_b.path.read_bytes() == PAYLOAD


@pytest.mark.anyio
async def test_zero_inode_eml_fallback_copy_proceeds_without_swap_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api_mod.os, "link", _no_links(errno.ENOTSUP))
    monkeypatch.setattr(api_mod, "rename_noreplace", _no_exclusive_rename("ENOTSUP"))
    monkeypatch.setattr(api_mod._upload_publish, "fd_identity", lambda _target: None)
    monkeypatch.setattr(api_mod._upload_publish, "stat_identity", lambda _path: None)
    inbox = tmp_path / "Inbox"
    manager = _RecordingJobManager()
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path),
        settings_path=tmp_path / "settings.json",
        manager=manager,
        worker_count=1,
    )
    app.state.settings.save(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.post(
            "/api/import",
            headers=await csrf_headers(client),
            files={"file": ("hello.eml", PAYLOAD, "message/rfc822")},
        )

    assert response.status_code == 202
    assert (inbox / "hello.eml").read_bytes() == PAYLOAD
    assert manager.requests == [("import", str((inbox / "hello.eml").resolve()))]


@pytest.mark.anyio
@pytest.mark.parametrize("zero_inode", [False, True])
@pytest.mark.usefixtures("requires_exclusive_rename")
async def test_part_consumed_recorded_before_on_publish_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, zero_inode: bool,
) -> None:
    monkeypatch.setattr(api_mod.os, "link", _no_links(errno.ENOTSUP))
    if zero_inode:
        monkeypatch.setattr(api_mod._upload_publish, "fd_identity", lambda _target: None)
        monkeypatch.setattr(api_mod._upload_publish, "stat_identity", lambda _path: None)
    real_rename = api_mod.rename_noreplace
    recreated: list[Path] = []

    def rename_and_recreate(source: Path, target: Path) -> None:
        real_rename(source, target)
        source.write_bytes(b"recreated part before on_publish")
        recreated.append(source)

    def failing_on_publish(_path: Path) -> None:
        raise RuntimeError("on_publish failed")

    monkeypatch.setattr(api_mod, "rename_noreplace", rename_and_recreate)
    inbox = tmp_path / "Inbox"
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")

    with pytest.raises(RuntimeError, match="on_publish failed"):
        await api_mod._write_import_file(
            settings,
            "hello.eml",
            _PausingReader([PAYLOAD], pause_at=-1),
            on_publish=failing_on_publish,
        )

    assert len(recreated) == 1
    assert recreated[0].read_bytes() == b"recreated part before on_publish"
    assert (inbox / "hello.eml").read_bytes() == PAYLOAD


@pytest.mark.anyio
@pytest.mark.parametrize("closes_target", [True, False])
async def test_sync_true_custom_copy_fn_when_os_dup_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, closes_target: bool,
) -> None:
    import dead_letter.backend._upload_publish as publish_mod

    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    part = inbox / ".upload-test.part"
    part.write_bytes(PAYLOAD)
    fsync_inodes: list[int] = []
    real_fsync = os.fsync

    def spy_fsync(fd: int) -> None:
        fsync_inodes.append(os.fstat(fd).st_ino)
        real_fsync(fd)

    def failing_dup(_fd: int) -> int:
        raise OSError(errno.EMFILE, "Too many open files")

    def custom_copy(src: Path, dst) -> None:
        if closes_target:
            with dst:
                dst.write(src.read_bytes())
        else:
            dst.write(src.read_bytes())

    monkeypatch.setattr(publish_mod.os, "fsync", spy_fsync)
    monkeypatch.setattr(publish_mod.os, "dup", failing_dup)

    if closes_target:
        with pytest.raises(UploadPublishError, match="Too many open files") as caught:
            await publish_mod.publish_upload(
                part,
                lambda i: inbox / f"c-{i}.eml",
                sync=True,
                link_fn=_no_links(errno.ENOTSUP),
                rename_fn=_no_exclusive_rename("ENOTSUP"),
                copy_fn=custom_copy,
            )
        assert caught.value.errno == errno.EMFILE
        assert caught.value.state == "quarantined"
        assert fsync_inodes == []
        assert _visible_eml(inbox) == []
    else:
        published = await publish_mod.publish_upload(
            part,
            lambda i: inbox / f"c-{i}.eml",
            sync=True,
            link_fn=_no_links(errno.ENOTSUP),
            rename_fn=_no_exclusive_rename("ENOTSUP"),
            copy_fn=custom_copy,
        )
        assert published.path.stat().st_ino in fsync_inodes
        assert published.path.read_bytes() == PAYLOAD


@pytest.mark.anyio
async def test_pre_copy_oserror_reports_pre_copy_failure_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api_mod.os, "link", _no_links(errno.ENOTSUP))
    monkeypatch.setattr(api_mod, "rename_noreplace", _no_exclusive_rename("ENOTSUP"))
    inbox = tmp_path / "Inbox"
    settings = WorkflowSettings(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")

    @contextmanager
    def failing_reserve(_path: Path) -> Iterator[None]:
        raise OSError(errno.EIO, "reserve I/O failure")
        yield  # pragma: no cover

    with pytest.raises(
        UploadPublishError,
        match=r"Upload publication failed before copy; empty destination file retained at .*reserve I/O failure",
    ) as caught:
        await api_mod._write_import_file(
            settings,
            "hello.eml",
            _PausingReader([PAYLOAD], pause_at=-1),
            reserve_copy=failing_reserve,
        )

    assert caught.value.state == "quarantined"
    assert caught.value.retained_path is not None
    assert caught.value.retained_path.read_bytes() == b""
    assert _visible_eml(inbox) == []
