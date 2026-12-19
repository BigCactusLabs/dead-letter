from __future__ import annotations

import errno
import re
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

import dead_letter.backend._upload_publish as publish_mod
import dead_letter.backend.api as api_mod
import dead_letter.backend.jobs as jobs_mod
from dead_letter.backend.api import create_app
from dead_letter.backend.filesystem import FilesystemBrowser
from dead_letter.backend.jobs import JobManager, ReservedDir
from dead_letter.backend.schemas import JobCreateRequest, JobCreateResponse, OutputLocation
from dead_letter.core.mime import APPLEDOUBLE_MAGIC
from dead_letter.core.types import BundleResult

from .helpers import csrf_headers


class _StubJobManager:
    def __init__(self) -> None:
        self.requests: list[JobCreateRequest] = []
        self.reserved_dirs: list[ReservedDir | None] = []

    async def create_job(
        self, request: JobCreateRequest, *, origin: str = "manual", reserved_dir: ReservedDir | None = None,
    ) -> JobCreateResponse:
        _ = origin
        self.requests.append(request)
        self.reserved_dirs.append(reserved_dir)
        return JobCreateResponse(
            id="batch-job-1",
            status="queued",
            output_location=OutputLocation(
                strategy="cabinet",
                cabinet_path="/tmp/Cabinet",
                bundle_path=None,
            ),
        )


def _make_app(tmp_path: Path, manager: _StubJobManager | None = None):
    inbox = tmp_path / "Inbox"
    cabinet = tmp_path / "Cabinet"
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path),
        settings_path=tmp_path / "settings.json",
        manager=manager or _StubJobManager(),
        worker_count=1,
    )
    app.state.settings.save(inbox_path=inbox, cabinet_path=cabinet)
    return app


@pytest.mark.anyio
async def test_import_batch_creates_batch_dir_and_directory_mode_job(tmp_path: Path) -> None:
    manager = _StubJobManager()
    app = _make_app(tmp_path, manager)
    inbox = tmp_path / "Inbox"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.post(
            "/api/import-batch",
            headers=await csrf_headers(client),
            files=[
                ("files", ("a.eml", b"From: a@b\n\nOne\n", "message/rfc822")),
                ("files", ("b.eml", b"From: c@d\n\nTwo\n", "message/rfc822")),
            ],
        )

    assert response.status_code == 202
    payload = response.json()
    assert payload["id"] == "batch-job-1"
    assert len(payload["imported_paths"]) == 2

    batch_dirs = [path for path in inbox.iterdir() if path.is_dir() and path.name.startswith("_batch-")]
    assert len(batch_dirs) == 1
    batch_dir = batch_dirs[0]
    assert re.fullmatch(r"_batch-[0-9a-f-]+", batch_dir.name)

    written = sorted(path.name for path in batch_dir.iterdir())
    assert written == ["a.eml", "b.eml"]

    request = manager.requests[0]
    assert request.mode == "directory"
    assert request.input_path == str(batch_dir.resolve())
    # The server reserved this directory, so its job may remove it once empty;
    # the job records the directory itself together with its identity.
    (reserved,) = manager.reserved_dirs
    assert reserved is not None
    assert reserved.path == batch_dir
    assert (reserved.st_dev, reserved.st_ino) == (batch_dir.lstat().st_dev, batch_dir.lstat().st_ino)


@pytest.mark.anyio
async def test_import_batch_refreshes_saved_roots_before_creating_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_inbox = tmp_path / "OldInbox"
    old_cabinet = tmp_path / "OldCabinet"
    new_inbox = tmp_path / "NewInbox"
    new_cabinet = tmp_path / "NewCabinet"
    manager = JobManager(worker_count=1, inbox_root=old_inbox, cabinet_root=old_cabinet)
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path),
        settings_path=tmp_path / "settings.json",
        manager=manager,
        worker_count=1,
    )
    app.state.settings.save(inbox_path=old_inbox, cabinet_path=old_cabinet)
    app.state.settings.save(inbox_path=new_inbox, cabinet_path=new_cabinet)
    bundle_roots: list[str] = []

    def fake_convert(path: str | Path, *, bundle_root: str | Path, options, source_handling):
        _ = (options, source_handling)
        src = Path(path)
        root = Path(bundle_root).resolve()
        bundle_roots.append(str(root))
        bundle = root / src.stem
        bundle.mkdir(parents=True, exist_ok=True)
        markdown = bundle / "message.md"
        markdown.write_text("ok", encoding="utf-8")
        source_artifact = bundle / src.name
        source_artifact.write_text("x", encoding="utf-8")
        src.unlink(missing_ok=True)
        return BundleResult(
            source=src,
            bundle=bundle,
            markdown=markdown,
            source_artifact=source_artifact,
            attachments=[],
            success=True,
            error=None,
            dry_run=False,
        ), None

    monkeypatch.setattr(jobs_mod, "run_bundle_conversion", fake_convert)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.post(
            "/api/import-batch",
            headers=await csrf_headers(client),
            files=[
                ("files", ("a.eml", b"From: a@b\n\nOne\n", "message/rfc822")),
                ("files", ("b.eml", b"From: c@d\n\nTwo\n", "message/rfc822")),
            ],
        )
        terminal = await manager.wait_for_terminal(response.json()["id"], timeout=5.0)

    assert response.status_code == 202
    imported_paths = [Path(path) for path in response.json()["imported_paths"]]
    assert {path.parent.parent for path in imported_paths} == {new_inbox.resolve()}
    assert response.json()["output_location"]["cabinet_path"] == str(new_cabinet.resolve())
    assert terminal.output_location.cabinet_path == str(new_cabinet.resolve())
    assert bundle_roots == [str(new_cabinet.resolve()), str(new_cabinet.resolve())]
    assert sorted(old_cabinet.iterdir()) == []


@pytest.mark.anyio
async def test_import_batch_rejects_empty_file_list(tmp_path: Path) -> None:
    app = _make_app(tmp_path)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.post(
            "/api/import-batch",
            headers=await csrf_headers(client),
            files=[],
        )

    assert response.status_code in (400, 422)


@pytest.mark.anyio
async def test_import_batch_rejects_non_eml_files(tmp_path: Path) -> None:
    app = _make_app(tmp_path)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.post(
            "/api/import-batch",
            headers=await csrf_headers(client),
            files=[
                ("files", ("good.eml", b"From: a@b\n\n", "message/rfc822")),
                ("files", ("bad.txt", b"not email", "text/plain")),
            ],
        )

    assert response.status_code == 422
    payload = response.json()
    assert "errors" in payload
    assert "bad.txt" in str(payload["errors"])


@pytest.mark.anyio
async def test_import_batch_requires_configured_settings(tmp_path: Path) -> None:
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path),
        settings_path=tmp_path / "settings.json",
        worker_count=1,
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.post(
            "/api/import-batch",
            headers=await csrf_headers(client),
            files=[("files", ("a.eml", b"From: a@b\n\n", "message/rfc822"))],
        )

    assert response.status_code == 409


@pytest.mark.anyio
async def test_import_batch_passes_options(tmp_path: Path) -> None:
    manager = _StubJobManager()
    app = _make_app(tmp_path, manager)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.post(
            "/api/import-batch",
            headers=await csrf_headers(client),
            files=[("files", ("a.eml", b"From: a@b\n\n", "message/rfc822"))],
            data={"options": '{"dry_run": true}'},
        )

    assert response.status_code == 202
    request = manager.requests[0]
    assert request.options.dry_run is True


@pytest.mark.anyio
async def test_import_batch_handles_filename_collisions(tmp_path: Path) -> None:
    manager = _StubJobManager()
    app = _make_app(tmp_path, manager)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.post(
            "/api/import-batch",
            headers=await csrf_headers(client),
            files=[
                ("files", ("same.eml", b"From: a@b\n\nOne\n", "message/rfc822")),
                ("files", ("same.eml", b"From: c@d\n\nTwo\n", "message/rfc822")),
            ],
        )

    assert response.status_code == 202
    paths = response.json()["imported_paths"]
    assert len(paths) == 2
    assert paths[0] != paths[1]


@pytest.mark.anyio
async def test_import_batch_rolls_back_reserved_batch_dir_when_job_creation_fails(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    inbox = tmp_path / "Inbox"

    async def boom(_request: JobCreateRequest, *, origin: str = "manual") -> JobCreateResponse:
        _ = origin
        raise RuntimeError("boom creating job")

    app.state.job_manager.create_job = boom

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.post(
            "/api/import-batch",
            headers=await csrf_headers(client),
            files=[
                ("files", ("a.eml", b"From: a@b\n\nOne\n", "message/rfc822")),
                ("files", ("b.eml", b"From: c@d\n\nTwo\n", "message/rfc822")),
            ],
        )

    assert response.status_code == 500
    assert sorted(inbox.iterdir()) == []


@pytest.mark.anyio
async def test_import_batch_rejects_oversized_file_with_413(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api_mod, "_MAX_IMPORT_FILE_BYTES", 5)
    manager = _StubJobManager()
    app = _make_app(tmp_path, manager)
    inbox = tmp_path / "Inbox"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.post(
            "/api/import-batch",
            headers=await csrf_headers(client),
            files=[("files", ("big.eml", b"123456", "message/rfc822"))],
        )

    assert response.status_code == 413
    payload = response.json()
    assert payload["errors"][0]["code"] == "invalid_request"
    assert "100 MB limit" in payload["errors"][0]["message"]
    assert manager.requests == []
    assert sorted(inbox.iterdir()) == []


@pytest.mark.anyio
async def test_import_batch_rejects_too_many_files_before_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api_mod, "_MAX_IMPORT_BATCH_FILES", 2)
    manager = _StubJobManager()
    app = _make_app(tmp_path, manager)
    inbox = tmp_path / "Inbox"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.post(
            "/api/import-batch",
            headers=await csrf_headers(client),
            files=[
                ("files", ("a.eml", b"From: a@b\n\nOne\n", "message/rfc822")),
                ("files", ("b.eml", b"From: c@d\n\nTwo\n", "message/rfc822")),
                ("files", ("c.eml", b"From: e@f\n\nThree\n", "message/rfc822")),
            ],
        )

    assert response.status_code == 413
    payload = response.json()
    assert payload["errors"][0]["code"] == "invalid_request"
    assert "at most 2 files" in payload["errors"][0]["message"]
    assert manager.requests == []
    assert sorted(inbox.iterdir()) == []


@pytest.mark.anyio
async def test_import_batch_rejects_aggregate_size_with_413_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api_mod, "_MAX_IMPORT_BATCH_BYTES", 10)
    manager = _StubJobManager()
    app = _make_app(tmp_path, manager)
    inbox = tmp_path / "Inbox"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.post(
            "/api/import-batch",
            headers=await csrf_headers(client),
            files=[
                ("files", ("a.eml", b"12345", "message/rfc822")),
                ("files", ("b.eml", b"678901", "message/rfc822")),
            ],
        )

    assert response.status_code == 413
    payload = response.json()
    assert payload["errors"][0]["code"] == "invalid_request"
    assert "batch upload exceeds 100 MB limit" in payload["errors"][0]["message"]
    assert manager.requests == []
    assert sorted(inbox.iterdir()) == []


@pytest.mark.anyio
async def test_import_batch_skips_appledouble_sidecars_and_converts_real_dot_underscore_eml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inbox = tmp_path / "Inbox"
    cabinet = tmp_path / "Cabinet"
    manager = JobManager(worker_count=1, inbox_root=inbox, cabinet_root=cabinet)
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path),
        settings_path=tmp_path / "settings.json",
        manager=manager,
        worker_count=1,
    )
    app.state.settings.save(inbox_path=inbox, cabinet_path=cabinet)

    converted: list[str] = []

    def fake_convert(path: str | Path, *, bundle_root: str | Path, options, source_handling):
        _ = (options, source_handling)
        src = Path(path)
        converted.append(src.name)
        bundle = Path(bundle_root).resolve() / src.stem
        bundle.mkdir(parents=True, exist_ok=True)
        markdown = bundle / "message.md"
        markdown.write_text("ok", encoding="utf-8")
        source_artifact = bundle / src.name
        source_artifact.write_text("x", encoding="utf-8")
        src.unlink(missing_ok=True)
        return BundleResult(
            source=src,
            bundle=bundle,
            markdown=markdown,
            source_artifact=source_artifact,
            attachments=[],
            success=True,
            error=None,
            dry_run=False,
        ), None

    monkeypatch.setattr(jobs_mod, "run_bundle_conversion", fake_convert)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.post(
            "/api/import-batch",
            headers=await csrf_headers(client),
            files=[
                ("files", ("._mail.eml", APPLEDOUBLE_MAGIC + b"\x00\x02\x00\x00", "message/rfc822")),
                ("files", ("._real.eml", b"From: a@b\nSubject: Real\n\nBody\n", "message/rfc822")),
                ("files", ("normal.eml", b"From: c@d\nSubject: Normal\n\nBody\n", "message/rfc822")),
            ],
        )
        assert response.status_code == 202
        terminal = await manager.wait_for_terminal(response.json()["id"], timeout=5.0)

    assert terminal.status == "succeeded"
    assert terminal.summary.written == 2
    assert sorted(converted) == ["._real.eml", "normal.eml"]


@pytest.mark.anyio
async def test_import_batch_copy_failure_does_not_cite_deleted_partial_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_link(_src: object, _dst: object) -> None:
        raise OSError(errno.ENOTSUP, "no link")

    def no_rename(_src: Path, _dst: Path) -> None:
        raise OSError(errno.ENOTSUP, "no rename")

    def failing_copy(source, target, *args: object) -> None:
        target.write(source.read(4))
        target.flush()
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(api_mod.os, "link", no_link)
    monkeypatch.setattr(api_mod, "rename_noreplace", no_rename)
    monkeypatch.setattr(publish_mod.shutil, "copyfileobj", failing_copy)
    manager = _StubJobManager()
    app = _make_app(tmp_path, manager)
    inbox = tmp_path / "Inbox"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.post(
            "/api/import-batch",
            headers=await csrf_headers(client),
            files=[("files", ("a.eml", b"From: a@b\n\nOne\n", "message/rfc822"))],
        )

    assert response.status_code == 500
    error = response.json()["errors"][0]
    assert error["code"] == "backend_error"
    assert error["message"].startswith("Batch upload copy failed and temporary staging directory was removed:")
    assert "I/O error" in error["message"]
    assert ".partial" not in error["message"]
    assert "_batch-" not in error["message"]
    assert manager.requests == []
    assert sorted(inbox.iterdir()) == []


@pytest.mark.anyio
@pytest.mark.parametrize("scenario", ["replaced_removed", "partial_removed_dir_remains", "partial_and_dir_remain"])
async def test_import_batch_copy_failure_formats_rmtree_and_replacement_outcomes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str,
) -> None:
    import os

    if scenario == "replaced_removed" and os.name == "nt":
        pytest.skip("Windows cannot replace a file that is open for writing")

    def no_link(_src: object, _dst: object) -> None:
        raise OSError(errno.ENOTSUP, "no link")

    def no_rename(_src: Path, _dst: Path) -> None:
        raise OSError(errno.ENOTSUP, "no rename")

    real_copy = publish_mod.shutil.copyfileobj

    def copy_hook(source, target, length) -> None:
        if scenario == "replaced_removed":
            real_copy(source, target, length)
            target.flush()
            dst_path = Path(target.name)
            other = dst_path.with_name("other.tmp")
            other.write_bytes(b"other writer")
            os.replace(other, dst_path)
            return
        target.write(source.read(4))
        target.flush()
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(api_mod.os, "link", no_link)
    monkeypatch.setattr(api_mod, "rename_noreplace", no_rename)
    monkeypatch.setattr(publish_mod.shutil, "copyfileobj", copy_hook)

    if scenario == "partial_removed_dir_remains":
        def partial_rmtree(path: Path, ignore_errors: bool = False) -> None:
            _ = ignore_errors
            for child in Path(path).iterdir():
                if child.name.endswith(".partial"):
                    child.unlink()

        monkeypatch.setattr(api_mod.shutil, "rmtree", partial_rmtree)
    elif scenario == "partial_and_dir_remain":
        monkeypatch.setattr(api_mod.shutil, "rmtree", lambda *_args, **_kwargs: None)

    manager = _StubJobManager()
    app = _make_app(tmp_path, manager)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.post(
            "/api/import-batch",
            headers=await csrf_headers(client),
            files=[("files", ("a.eml", b"From: a@b\n\nOne\n", "message/rfc822"))],
        )

    assert response.status_code == 500
    message = response.json()["errors"][0]["message"]
    assert manager.requests == []
    if scenario == "replaced_removed":
        assert message == (
            "Batch upload copy failed and temporary staging directory was removed: "
            "upload destination was replaced during copy"
        )
        assert "_batch-" not in message
        assert "left untouched" not in message
    elif scenario == "partial_removed_dir_remains":
        assert "partial file was removed, but temporary staging directory" in message
        assert "could not be removed" in message
        assert ".partial" not in message
        assert "I/O error" in message
    else:
        assert "could not be removed and partial file remains at" in message
        assert ".partial" in message
        assert "I/O error" in message
