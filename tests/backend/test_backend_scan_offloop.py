"""Directory scans for job creation and the browser stay off the event loop (#317 part 1)."""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

import dead_letter.backend.jobs as jobs_mod
from dead_letter.backend.api import create_app
from dead_letter.backend.filesystem import FilesystemBrowser
from dead_letter.backend.jobs import JobManager
from dead_letter.backend.schemas import JobCreateRequest
from dead_letter.core.types import BundleResult


class _Heartbeat:
    """Counts event-loop ticks; a blocked loop stops the count."""

    def __init__(self, interval: float = 0.005) -> None:
        self.ticks = 0
        self._interval = interval
        self._task: asyncio.Task[None] | None = None

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self._interval)
            self.ticks += 1

    async def __aenter__(self) -> _Heartbeat:
        self._task = asyncio.create_task(self._run())
        await asyncio.sleep(0)
        return self

    async def __aexit__(self, *_exc: object) -> None:
        assert self._task is not None
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass


def _recording_bundle(converted: list[str], cabinet: Path):
    def fake(path: str | Path, **_kwargs: object) -> BundleResult:
        src = Path(path)
        converted.append(str(src))
        bundle = cabinet / src.stem
        bundle.mkdir(parents=True, exist_ok=True)
        markdown = bundle / "message.md"
        markdown.write_text("ok", encoding="utf-8")
        return BundleResult(
            source=src, bundle=bundle, markdown=markdown, source_artifact=bundle / src.name,
            attachments=[], success=True, error=None, dry_run=False,
        )

    return fake


def _manager(tmp_path: Path, cabinet: Path) -> JobManager:
    inbox = tmp_path / "Inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    cabinet.mkdir(parents=True, exist_ok=True)
    return JobManager(worker_count=1, inbox_root=inbox, cabinet_root=cabinet)


@pytest.mark.anyio
async def test_directory_job_creation_does_not_block_event_loop_during_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "in"
    for index in range(4):
        (root / f"d{index}").mkdir(parents=True)
        (root / f"d{index}" / "m.eml").write_text("x", encoding="utf-8")
    converted: list[str] = []
    monkeypatch.setattr(jobs_mod, "core_convert_to_bundle", _recording_bundle(converted, tmp_path / "Cabinet"))
    manager = _manager(tmp_path, tmp_path / "Cabinet")

    real_scandir = os.scandir

    def slow_scandir(path=".", *args, **kwargs):
        time.sleep(0.05)
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", slow_scandir)
    async with _Heartbeat() as heartbeat:
        created = await manager.create_job(JobCreateRequest(mode="directory", input_path=str(root)))
        ticks_during_create = heartbeat.ticks
    monkeypatch.setattr(os, "scandir", real_scandir)

    # Five directory reads at 50 ms each: a free loop ticks many times meanwhile.
    assert ticks_during_create >= 10
    terminal = await manager.wait_for_terminal(created.id, timeout=3.0)
    assert terminal.status == "succeeded"
    assert terminal.progress.total == 4


@pytest.mark.anyio
async def test_directory_job_scan_does_not_descend_into_cabinet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "in"
    cabinet = root / "Cabinet"
    (root / "keep").mkdir(parents=True)
    (root / "keep" / "a.eml").write_text("x", encoding="utf-8")
    (cabinet / "bundle" / "deep").mkdir(parents=True)
    (cabinet / "bundle" / "deep" / "old.eml").write_text("x", encoding="utf-8")
    converted: list[str] = []
    monkeypatch.setattr(jobs_mod, "core_convert_to_bundle", _recording_bundle(converted, tmp_path / "out"))
    manager = _manager(tmp_path, cabinet)

    scanned: list[Path] = []
    real_scandir = os.scandir

    def recording_scandir(path=".", *args, **kwargs):
        scanned.append(Path(os.fsdecode(path)).resolve())
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", recording_scandir)
    created = await manager.create_job(JobCreateRequest(mode="directory", input_path=str(root)))
    monkeypatch.setattr(os, "scandir", real_scandir)

    terminal = await manager.wait_for_terminal(created.id, timeout=3.0)
    assert terminal.status == "succeeded"
    assert converted == [str((root / "keep" / "a.eml").resolve())]
    assert (root / "keep").resolve() in scanned
    assert [path for path in scanned if path.is_relative_to(cabinet.resolve())] == []


@pytest.mark.anyio
async def test_directory_job_scan_results_and_order_are_pinned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "in"
    cabinet = root / "Cabinet"
    outside = tmp_path / "outside"
    for directory in (root / "b", root / "A" / "nested", root / ".hidden", cabinet, outside, root / "dir.eml"):
        directory.mkdir(parents=True, exist_ok=True)
    (root / "z.eml").write_text("x", encoding="utf-8")
    (root / "Upper.EML").write_text("x", encoding="utf-8")
    (root / "b" / "m.eml").write_text("x", encoding="utf-8")
    (root / "A" / "nested" / "n.Eml").write_text("x", encoding="utf-8")
    (root / ".hidden" / "h.eml").write_text("x", encoding="utf-8")
    (root / "notes.txt").write_text("x", encoding="utf-8")
    (cabinet / "c.eml").write_text("x", encoding="utf-8")
    (outside / "o.eml").write_text("x", encoding="utf-8")
    (outside / "sub").mkdir()
    (outside / "sub" / "s.eml").write_text("x", encoding="utf-8")
    (root / "alias.eml").symlink_to(root / "z.eml")
    (root / "into-cabinet.eml").symlink_to(cabinet / "c.eml")
    (root / "escape.eml").symlink_to(outside / "o.eml")
    (root / "broken.eml").symlink_to(root / "missing.eml")
    (root / "linkdir").symlink_to(outside, target_is_directory=True)
    (root / "loopdir").symlink_to(root / "b", target_is_directory=True)
    (cabinet / "back.eml").symlink_to(root / "b" / "m.eml")
    converted: list[str] = []
    monkeypatch.setattr(jobs_mod, "core_convert_to_bundle", _recording_bundle(converted, tmp_path / "out"))
    manager = _manager(tmp_path, cabinet)

    created = await manager.create_job(JobCreateRequest(mode="directory", input_path=str(root)))
    terminal = await manager.wait_for_terminal(created.id, timeout=3.0)

    resolved_root = root.resolve()
    assert terminal.status == "succeeded"
    # The job sorts Path objects, whose order is case-insensitive on Windows;
    # sort the expected Paths the same way before converting them to strings.
    expected = sorted(
        resolved_root / relative
        for relative in (".hidden/h.eml", "A/nested/n.Eml", "Upper.EML", "b/m.eml", "z.eml")
    )
    assert [Path(path).relative_to(resolved_root).as_posix() for path in converted] == [
        path.relative_to(resolved_root).as_posix() for path in expected
    ]


@pytest.mark.anyio
async def test_directory_job_validation_errors_are_unchanged(tmp_path: Path) -> None:
    cabinet = tmp_path / "Cabinet"
    manager = _manager(tmp_path, cabinet)
    missing = tmp_path / "missing"
    not_dir = tmp_path / "file.eml"
    not_dir.write_text("x", encoding="utf-8")

    with pytest.raises(ValueError, match=r"^Input directory does not exist: "):
        await manager.create_job(JobCreateRequest(mode="directory", input_path=str(missing)))
    with pytest.raises(ValueError, match=r"^Input directory does not exist: "):
        await manager.create_job(JobCreateRequest(mode="directory", input_path=str(not_dir)))
    with pytest.raises(ValueError, match=r"^Cabinet sources are not allowed: "):
        await manager.create_job(JobCreateRequest(mode="directory", input_path=str(cabinet)))
    with pytest.raises(ValueError, match=r"^Input file does not exist: "):
        await manager.create_job(JobCreateRequest(mode="file", input_path=str(tmp_path / "Inbox")))
    text_file = tmp_path / "notes.txt"
    text_file.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match=r"^Input must be a \.eml file: "):
        await manager.create_job(JobCreateRequest(mode="file", input_path=str(text_file)))


@pytest.mark.anyio
async def test_directory_job_scan_uses_roots_captured_before_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "in"
    root.mkdir()
    (root / "a.eml").write_text("x", encoding="utf-8")
    first_cabinet = tmp_path / "Cabinet"
    converted: list[str] = []
    monkeypatch.setattr(jobs_mod, "core_convert_to_bundle", _recording_bundle(converted, first_cabinet))
    manager = _manager(tmp_path, first_cabinet)

    real_scandir = os.scandir
    switched = False

    def switching_scandir(path=".", *args, **kwargs):
        nonlocal switched
        if not switched:
            switched = True
            # A settings change racing the scan must not change this job's roots.
            manager.update_roots(inbox_root=tmp_path / "Inbox", cabinet_root=root)
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", switching_scandir)
    created = await manager.create_job(JobCreateRequest(mode="directory", input_path=str(root)))
    monkeypatch.setattr(os, "scandir", real_scandir)

    assert created.output_location.cabinet_path == str(first_cabinet.resolve())
    terminal = await manager.wait_for_terminal(created.id, timeout=3.0)
    assert terminal.progress.total == 1


def _browser_tree(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    (root / "mail").mkdir(parents=True)
    for name in ("b.eml", "A.eml", "c.txt", ".dot.eml"):
        (root / "mail" / name).write_text("x", encoding="utf-8")
    for name in ("zeta", "Alpha", "beta"):
        (root / "mail" / name).mkdir()
    return root


def test_browser_listing_order_is_pinned(tmp_path: Path) -> None:
    browser = FilesystemBrowser(root=_browser_tree(tmp_path))

    assert [(entry.type, entry.name) for entry in browser.list_dir("mail")] == [
        ("directory", "Alpha"),
        ("directory", "beta"),
        ("directory", "zeta"),
        ("file", "A.eml"),
        ("file", "b.eml"),
        ("file", "c.txt"),
    ]
    assert [entry.name for entry in browser.list_dir("mail", filter_ext=".EML")] == [
        "Alpha", "beta", "zeta", "A.eml", "b.eml",
    ]


@pytest.mark.anyio
async def test_fs_list_does_not_block_event_loop(tmp_path: Path) -> None:
    browser = FilesystemBrowser(root=_browser_tree(tmp_path))
    app = create_app(browser=browser, settings_path=tmp_path / "settings.json", worker_count=1)
    real_list_dir = browser.list_dir
    observed: list[int] = []
    heartbeat = _Heartbeat()

    def slow_list_dir(*args, **kwargs):
        before = heartbeat.ticks
        time.sleep(0.2)
        observed.append(heartbeat.ticks - before)
        return real_list_dir(*args, **kwargs)

    browser.list_dir = slow_list_dir  # type: ignore[method-assign]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        async with heartbeat:
            response = await client.get("/api/fs/list", params={"path": "mail"})

    assert response.status_code == 200
    assert [entry["name"] for entry in response.json()["entries"]] == [
        "Alpha", "beta", "zeta", "A.eml", "b.eml", "c.txt",
    ]
    assert observed and observed[0] >= 10


@pytest.mark.anyio
async def test_fs_list_error_responses_are_unchanged(tmp_path: Path) -> None:
    root = _browser_tree(tmp_path)
    app = create_app(browser=FilesystemBrowser(root=root), settings_path=tmp_path / "settings.json", worker_count=1)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        missing = await client.get("/api/fs/list", params={"path": "nope"})
        not_dir = await client.get("/api/fs/list", params={"path": "mail/b.eml"})
        escape = await client.get("/api/fs/list", params={"path": "../x"})

    assert missing.status_code == 404
    assert missing.json()["errors"][0]["message"] == "path does not exist: nope"
    assert not_dir.status_code == 400
    assert not_dir.json()["errors"][0]["message"] == "path is not a directory: mail/b.eml"
    assert escape.status_code == 403
    assert escape.json()["errors"][0]["message"] == "path escapes configured root: ../x"
