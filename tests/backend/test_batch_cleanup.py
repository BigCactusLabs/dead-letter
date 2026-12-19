from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from dead_letter.backend.api import create_app
from dead_letter.backend.filesystem import FilesystemBrowser
from dead_letter.backend.jobs import JobManager, ReservedDir
from dead_letter.backend.schemas import JobCreateRequest, JobOptions
from dead_letter.core.types import BundleResult

from .helpers import csrf_headers


def _make_success_result(source: Path, bundle: Path) -> BundleResult:
    return BundleResult(
        source=source,
        bundle=bundle,
        markdown=None,
        source_artifact=None,
        attachments=[],
        success=True,
        error=None,
        dry_run=False,
        error_code=None,
        html_repair_available=False,
        plain_text_fallback_available=False,
    )


@pytest.mark.anyio
async def test_batch_dir_removed_after_job_succeeds_with_delete_eml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inbox = tmp_path / "Inbox"
    cabinet = tmp_path / "Cabinet"
    cabinet.mkdir()
    batch_dir = inbox / "_batch-test123"
    batch_dir.mkdir(parents=True)
    eml = batch_dir / "a.eml"
    eml.write_bytes(b"From: a@b\n\nHello\n")

    def fake_convert(path, *, bundle_root, options, source_handling):
        _ = (bundle_root, options)
        result = _make_success_result(Path(path), cabinet / "a")
        if source_handling == "delete":
            Path(path).unlink(missing_ok=True)
        return result, None

    import dead_letter.backend.jobs as jobs_mod

    monkeypatch.setattr(jobs_mod, "run_bundle_conversion", fake_convert)

    manager = JobManager(worker_count=1, inbox_root=inbox, cabinet_root=cabinet)
    job = await manager.create_job(
        JobCreateRequest(
            mode="directory",
            input_path=str(batch_dir),
            options=JobOptions(delete_eml=True),
        ),
        origin="import",
        reserved_dir=ReservedDir.capture(batch_dir, inbox),
    )

    final = await manager.wait_for_terminal(job.id, timeout=5.0)
    assert final.status == "succeeded"
    assert not batch_dir.exists()


@pytest.mark.anyio
async def test_batch_dir_preserved_when_not_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inbox = tmp_path / "Inbox"
    cabinet = tmp_path / "Cabinet"
    cabinet.mkdir()
    batch_dir = inbox / "_batch-test456"
    batch_dir.mkdir(parents=True)
    eml = batch_dir / "a.eml"
    eml.write_bytes(b"From: a@b\n\nHello\n")

    def fake_convert(path, *, bundle_root, options, source_handling):
        _ = (path, bundle_root, options, source_handling)
        return _make_success_result(eml, cabinet / "a"), None

    import dead_letter.backend.jobs as jobs_mod

    monkeypatch.setattr(jobs_mod, "run_bundle_conversion", fake_convert)

    manager = JobManager(worker_count=1, inbox_root=inbox, cabinet_root=cabinet)
    job = await manager.create_job(
        JobCreateRequest(
            mode="directory",
            input_path=str(batch_dir),
            options=JobOptions(delete_eml=False),
        ),
        origin="import",
        reserved_dir=ReservedDir.capture(batch_dir, inbox),
    )

    final = await manager.wait_for_terminal(job.id, timeout=5.0)
    assert final.status == "succeeded"
    assert batch_dir.exists()
    assert eml.exists()


@pytest.mark.anyio
async def test_non_batch_dir_not_cleaned_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inbox = tmp_path / "Inbox"
    cabinet = tmp_path / "Cabinet"
    cabinet.mkdir()
    normal_dir = inbox / "regular"
    normal_dir.mkdir(parents=True)
    eml = normal_dir / "a.eml"
    eml.write_bytes(b"From: a@b\n\nHello\n")

    def fake_convert(path, *, bundle_root, options, source_handling):
        _ = (bundle_root, options)
        result = _make_success_result(Path(path), cabinet / "a")
        if source_handling == "delete":
            Path(path).unlink(missing_ok=True)
        return result, None

    import dead_letter.backend.jobs as jobs_mod

    monkeypatch.setattr(jobs_mod, "run_bundle_conversion", fake_convert)

    manager = JobManager(worker_count=1, inbox_root=inbox, cabinet_root=cabinet)
    job = await manager.create_job(
        JobCreateRequest(
            mode="directory",
            input_path=str(normal_dir),
            options=JobOptions(delete_eml=True),
        ),
        origin="import",
    )

    final = await manager.wait_for_terminal(job.id, timeout=5.0)
    assert final.status == "succeeded"
    assert normal_dir.exists()


# --- ownership (#402) ------------------------------------------------------

_EML = b"From: alice@example.com\r\nTo: bob@example.com\r\nSubject: hi\r\nMessage-ID: <1@example.com>\r\n\r\nhello\r\n"


def _api_app(tmp_path: Path):
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path), settings_path=tmp_path / "settings.json", worker_count=1,
    )
    app.state.settings.save(inbox_path=tmp_path / "Inbox", cabinet_path=tmp_path / "Cabinet")
    return app


async def _wait_terminal(client: AsyncClient, job_id: str) -> dict:
    for _ in range(500):
        snapshot = (await client.get(f"/api/jobs/{job_id}")).json()
        if snapshot["status"] not in ("queued", "running"):
            return snapshot
        await asyncio.sleep(0.01)
    raise AssertionError("job did not finish")


@pytest.mark.anyio
@pytest.mark.parametrize("parent", ["Inbox", "Projects"])
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry_run", "real"])
@pytest.mark.parametrize("contents", [[], ["one.eml"]], ids=["empty", "with_eml"])
async def test_caller_chosen_batch_named_directory_is_never_removed(
    tmp_path: Path, parent: str, dry_run: bool, contents: list[str],
) -> None:
    app = _api_app(tmp_path)
    folder = tmp_path / parent / "_batch-2024"
    folder.mkdir(parents=True)
    for name in contents:
        (folder / name).write_bytes(_EML)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.post(
            "/api/jobs",
            headers=await csrf_headers(client),
            json={"mode": "directory", "input_path": str(folder), "options": {"dry_run": dry_run}},
        )
        assert response.status_code == 202
        final = await _wait_terminal(client, response.json()["id"])

    assert final["status"] == "succeeded"
    assert folder.is_dir()
    if dry_run:
        assert sorted(path.name for path in folder.iterdir()) == contents


@pytest.mark.anyio
@pytest.mark.parametrize("origin", ["manual", "watch", "import"])
async def test_job_manager_keeps_unowned_empty_batch_named_directory(
    tmp_path: Path, origin: str,
) -> None:
    folder = tmp_path / "Inbox" / "_batch-user"
    folder.mkdir(parents=True)
    (tmp_path / "Cabinet").mkdir()
    manager = JobManager(worker_count=1, inbox_root=tmp_path / "Inbox", cabinet_root=tmp_path / "Cabinet")

    job = await manager.create_job(JobCreateRequest(mode="directory", input_path=str(folder)), origin=origin)

    assert (await manager.wait_for_terminal(job.id, timeout=5.0)).status == "succeeded"
    assert folder.is_dir()


@pytest.mark.anyio
async def test_owned_batch_dir_is_kept_after_dry_run(tmp_path: Path) -> None:
    folder = tmp_path / "Inbox" / "_batch-reserved"
    folder.mkdir(parents=True)
    (tmp_path / "Cabinet").mkdir()
    manager = JobManager(worker_count=1, inbox_root=tmp_path / "Inbox", cabinet_root=tmp_path / "Cabinet")

    job = await manager.create_job(
        JobCreateRequest(mode="directory", input_path=str(folder), options=JobOptions(dry_run=True)),
        origin="import", reserved_dir=ReservedDir.capture(folder, folder.parent),
    )

    assert (await manager.wait_for_terminal(job.id, timeout=5.0)).status == "succeeded"
    assert folder.is_dir()


@pytest.mark.anyio
async def test_import_batch_reserved_dir_removed_when_empty_after_real_run(tmp_path: Path) -> None:
    app = _api_app(tmp_path)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.post(
            "/api/import-batch",
            headers=await csrf_headers(client),
            files=[("files", ("a.eml", _EML, "message/rfc822"))],
            data={"options": '{"delete_eml": true}'},
        )
        assert response.status_code == 202
        final = await _wait_terminal(client, response.json()["id"])

    assert final["status"] == "succeeded"
    assert [path.name for path in (tmp_path / "Inbox").iterdir() if path.name.startswith("_batch-")] == []


@pytest.mark.anyio
async def test_import_batch_reserved_dir_kept_after_dry_run(tmp_path: Path) -> None:
    app = _api_app(tmp_path)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.post(
            "/api/import-batch",
            headers=await csrf_headers(client),
            files=[("files", ("a.eml", _EML, "message/rfc822"))],
            data={"options": '{"dry_run": true}'},
        )
        assert response.status_code == 202
        final = await _wait_terminal(client, response.json()["id"])

    assert final["status"] == "succeeded"
    (batch_dir,) = [path for path in (tmp_path / "Inbox").iterdir() if path.name.startswith("_batch-")]
    assert [path.name for path in batch_dir.iterdir()] == ["a.eml"]


# --- the recorded reservation, not the input path, decides cleanup ---------


def _reserved(tmp_path: Path) -> tuple[Path, ReservedDir, JobManager]:
    inbox = tmp_path / "Inbox"
    folder = inbox / "_batch-reserved"
    folder.mkdir(parents=True)
    (tmp_path / "Cabinet").mkdir()
    reserved = ReservedDir.capture(folder, inbox)
    return folder, reserved, JobManager(worker_count=1, inbox_root=inbox, cabinet_root=tmp_path / "Cabinet")


async def _run_reserved_job(manager: JobManager, input_path: Path, reserved: ReservedDir) -> None:
    job = await manager.create_job(
        JobCreateRequest(mode="directory", input_path=str(input_path)), origin="import", reserved_dir=reserved,
    )
    assert (await manager.wait_for_terminal(job.id, timeout=5.0)).status == "succeeded"


@pytest.mark.anyio
async def test_reserved_dir_replaced_by_another_empty_dir_is_kept(tmp_path: Path) -> None:
    folder, reserved, manager = _reserved(tmp_path)
    # Create the replacement while the reserved directory still exists, so it
    # cannot reuse its inode number, then swap it into place.
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    folder.rename(tmp_path / "reserved-moved")
    replacement.rename(folder)
    assert folder.lstat().st_ino != (tmp_path / "reserved-moved").lstat().st_ino

    await _run_reserved_job(manager, folder, reserved)

    assert folder.is_dir()
    assert (tmp_path / "reserved-moved").is_dir()


@pytest.mark.anyio
async def test_reserved_dir_replaced_by_symlink_keeps_link_and_target(tmp_path: Path) -> None:
    folder, reserved, manager = _reserved(tmp_path)
    user_dir = tmp_path / "UserEmpty"
    user_dir.mkdir()
    folder.rmdir()
    folder.symlink_to(user_dir, target_is_directory=True)

    await _run_reserved_job(manager, folder, reserved)

    assert folder.is_symlink()
    assert user_dir.is_dir()


@pytest.mark.anyio
async def test_reserved_dir_moved_away_leaves_user_directory_alone(tmp_path: Path) -> None:
    folder, reserved, manager = _reserved(tmp_path)
    moved = tmp_path / "Projects"
    folder.rename(moved)  # the job's input path now names the user's directory

    await _run_reserved_job(manager, moved, reserved)

    assert moved.is_dir()
    assert not folder.exists()


@pytest.mark.anyio
async def test_cleanup_removes_only_the_recorded_path_not_the_input_path(tmp_path: Path) -> None:
    folder, reserved, manager = _reserved(tmp_path)
    other = tmp_path / "Inbox" / "_batch-other"
    other.mkdir()

    await _run_reserved_job(manager, other, reserved)

    assert other.is_dir()
    assert not folder.exists()


def test_reserved_dir_without_inode_numbers_falls_back_to_name_and_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import types

    import dead_letter.backend.jobs as jobs_mod

    inbox = tmp_path / "Inbox"
    good = inbox / "_batch-x"
    good.mkdir(parents=True)
    elsewhere = tmp_path / "_batch-y"
    elsewhere.mkdir()
    real_lstat = os.lstat

    def lstat_without_inode(path):
        info = real_lstat(path)
        return types.SimpleNamespace(st_mode=info.st_mode, st_dev=info.st_dev, st_ino=0)

    monkeypatch.setattr(jobs_mod.os, "lstat", lstat_without_inode)

    assert ReservedDir.capture(good, inbox).still_identifies()
    assert not ReservedDir.capture(elsewhere, inbox).still_identifies()
    assert not ReservedDir(path=inbox / "plain", inbox_root=inbox, st_dev=0, st_ino=0).still_identifies()
