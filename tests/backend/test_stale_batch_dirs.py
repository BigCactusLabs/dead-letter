"""Server start removes empty batch directories an earlier process left behind (#407)."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from uuid import uuid4

import pytest

from dead_letter.backend import api, jobs
from dead_letter.backend.api import create_app
from dead_letter.backend.filesystem import FilesystemBrowser
from dead_letter.backend.jobs import remove_stale_batch_dirs
from dead_letter.backend.settings import SettingsStore

HOUR = 60 * 60


def _age(path: Path, seconds: float) -> Path:
    then = time.time() - seconds
    os.utime(path, (then, then))
    return path


def _batch(parent: Path, *, age: float = 2 * HOUR, name: str | None = None) -> Path:
    path = parent / (name or f"_batch-{uuid4()}")
    path.mkdir(parents=True)
    return _age(path, age)


@pytest.fixture
def inbox(tmp_path: Path) -> Path:
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    return inbox


async def _start_and_stop(tmp_path: Path, inbox: Path) -> None:
    settings_path = tmp_path / "settings.json"
    SettingsStore(settings_path).save(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")
    app = create_app(browser=FilesystemBrowser(root=tmp_path), settings_path=settings_path, worker_count=1)
    async with app.router.lifespan_context(app):
        pass


@pytest.mark.anyio
async def test_start_removes_only_empty_old_batch_directories(tmp_path: Path, inbox: Path) -> None:
    stale = [_batch(inbox), _batch(inbox, age=HOUR + 60)]
    recent = _batch(inbox, age=HOUR - 60)
    future = _batch(inbox, age=-HOUR)
    full = _batch(inbox)
    (full / "mail.eml").write_bytes(b"From: a@example.com\n\nkeep\n")
    _age(full, 2 * HOUR)
    nested_parent = inbox / "folder"
    nested = _batch(nested_parent)
    _age(nested_parent, 2 * HOUR)
    plain_file = inbox / f"_batch-{uuid4()}"
    plain_file.write_text("not a directory")
    _age(plain_file, 2 * HOUR)

    await _start_and_stop(tmp_path, inbox)

    assert not any(path.exists() for path in stale)
    assert recent.is_dir() and future.is_dir() and nested.is_dir()
    assert (full / "mail.eml").read_bytes().endswith(b"keep\n")
    assert plain_file.read_text() == "not a directory"


UUID_TEXT = "3f2b8c1e-5d4a-4e6f-8a7b-9c0d1e2f3a4b"


@pytest.mark.parametrize("name", [
    f"_batch-{UUID_TEXT.upper()}",
    f"_batch-{UUID_TEXT.replace('-', '')}",
    f"_batch-{{{UUID_TEXT}}}",
    f"_batch-{UUID_TEXT}-2",
    f"_batch-{UUID_TEXT[:-1]}",
    f"_batch-{UUID_TEXT[:-1]}g",
    # import-batch creates version 4 only: the nil UUID and a version 1 UUID.
    "_batch-00000000-0000-0000-0000-000000000000",
    "_batch-3f2b8c1e-5d4a-11ee-8a7b-9c0d1e2f3a4b",
    f"_batch_{UUID_TEXT}",
    f"x_batch-{UUID_TEXT}",
    f"batch-{UUID_TEXT}",
    UUID_TEXT,
    "_batch-",
    "_batch-notes",
])
def test_other_names_are_left_alone(inbox: Path, name: str) -> None:
    kept = _batch(inbox, name=name)

    remove_stale_batch_dirs(inbox)

    assert kept.is_dir()


def test_the_exact_name_is_removed(inbox: Path) -> None:
    stale = _batch(inbox, name=f"_batch-{UUID_TEXT}")

    remove_stale_batch_dirs(inbox)

    assert not stale.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="creating symlinks needs a privilege on Windows")
def test_a_symlink_and_its_target_are_left_alone(tmp_path: Path, inbox: Path) -> None:
    target = _batch(tmp_path / "elsewhere")
    link = inbox / f"_batch-{uuid4()}"
    link.symlink_to(target, target_is_directory=True)
    then = time.time() - 2 * HOUR
    os.utime(link, (then, then), follow_symlinks=False)

    remove_stale_batch_dirs(inbox)

    assert link.is_symlink() and target.is_dir()


@pytest.mark.anyio
async def test_missing_inbox_does_not_block_startup(tmp_path: Path, inbox: Path) -> None:
    settings_path = tmp_path / "settings.json"
    SettingsStore(settings_path).save(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")
    inbox.rmdir()
    app = create_app(browser=FilesystemBrowser(root=tmp_path), settings_path=settings_path, worker_count=1)

    async with app.router.lifespan_context(app):
        assert not inbox.exists()


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs POSIX permissions that apply to this user",
)
@pytest.mark.anyio
@pytest.mark.parametrize("mode", [0o000, 0o500])
async def test_unreadable_or_read_only_inbox_does_not_block_startup(
    tmp_path: Path, inbox: Path, mode: int,
) -> None:
    kept = _batch(inbox)
    settings_path = tmp_path / "settings.json"
    SettingsStore(settings_path).save(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")
    inbox.chmod(mode)
    try:
        app = create_app(browser=FilesystemBrowser(root=tmp_path), settings_path=settings_path, worker_count=1)
        async with app.router.lifespan_context(app):
            pass
    finally:
        inbox.chmod(0o700)

    assert kept.is_dir()


def test_one_failed_removal_does_not_stop_the_others(inbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    refused, stale = _batch(inbox), _batch(inbox)
    real = os.rmdir

    def rmdir(path, *args, **kwargs):
        if Path(path) == refused:
            raise PermissionError(13, "Permission denied", str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(jobs.os, "rmdir", rmdir)

    remove_stale_batch_dirs(inbox)

    assert refused.is_dir() and not stale.exists()


@pytest.mark.anyio
async def test_start_without_settings_scans_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def scan(_inbox: Path) -> None:
        raise AssertionError("no Inbox is configured")

    monkeypatch.setattr(api, "remove_stale_batch_dirs", scan)
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path), settings_path=tmp_path / "settings.json", worker_count=1,
    )

    async with app.router.lifespan_context(app):
        pass
