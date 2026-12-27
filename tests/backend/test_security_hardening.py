"""Regression tests for POSIX confidentiality, path hardening, and resource bounds."""

from __future__ import annotations

import asyncio
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

import dead_letter.backend._api_routes as api_routes_mod
import dead_letter.backend.api as api_mod
import dead_letter.backend.mbox_cli as mbox_cli_mod
import dead_letter.backend.uploads as uploads_mod
from dead_letter.backend._upload_publish import open_exclusive_private
from dead_letter.backend.api import create_app
from dead_letter.backend.filesystem import FilesystemBrowser
from dead_letter.backend.jobs import JobManager
from dead_letter.backend.settings import SettingsStore
from dead_letter.backend.watch import WatchManager
from dead_letter.core.types import ConvertOptions

from .helpers import csrf_headers


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits only")
def test_open_exclusive_private_sets_owner_only_mode(tmp_path: Path) -> None:
    target = tmp_path / "secret.part"
    with open_exclusive_private(target) as handle:
        handle.write(b"data")
    mode = stat.S_IMODE(target.stat().st_mode)
    assert mode & 0o077 == 0


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits only")
def test_staging_settings_and_batch_dirs_are_owner_only(tmp_path: Path) -> None:
    inbox = tmp_path / "Inbox"
    cabinet = tmp_path / "Cabinet"
    staging = uploads_mod.prepare_staging_dir(inbox)
    assert stat.S_IMODE(staging.stat().st_mode) & 0o077 == 0

    settings_file = tmp_path / "private-cfg" / "settings.json"
    SettingsStore(settings_file).save(inbox_path=inbox, cabinet_path=cabinet)
    assert stat.S_IMODE(settings_file.parent.stat().st_mode) & 0o077 == 0

    batch_dir = inbox / "_batch-test"
    with api_mod._reserve_batch_import_dir(batch_dir):
        assert stat.S_IMODE(batch_dir.stat().st_mode) & 0o077 == 0


@pytest.mark.parametrize(
    ("filename", "expected_name"),
    [
        ("CON.eml", "_CON.eml"),
        ("prn.eml", "_prn.eml"),
        ("NUL.tar.eml", "_NUL.tar.eml"),
        ("COM1.eml", "_COM1.eml"),
        ("lpt9.eml", "_lpt9.eml"),
        ("hello.eml", "hello.eml"),
    ],
)
def test_import_target_sanitizes_reserved_windows_stems(
    tmp_path: Path, filename: str, expected_name: str,
) -> None:
    target = api_mod._import_target_in_dir(tmp_path, filename)
    assert target.name == expected_name


@pytest.mark.parametrize(
    ("filename", "expected_stem"),
    [
        ("CON.mbox", "_CON"),
        ("NUL.tar.gz", "_NUL"),
        ("aux.zip", "_aux"),
        ("LPT1.tgz", "_LPT1"),
        ("archive.mbox", "archive"),
    ],
)
def test_upload_parse_filename_sanitizes_reserved_windows_stems(
    filename: str, expected_stem: str,
) -> None:
    _name, stem = uploads_mod._parse_filename(filename)
    assert stem == expected_stem


@pytest.mark.anyio
async def test_open_folder_rejects_unc_and_macos_app_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path),
        settings_path=tmp_path / "settings.json",
        worker_count=1,
    )
    popen = MagicMock()
    monkeypatch.setattr(api_mod.subprocess, "Popen", popen)

    # UNC path check
    unc_settings = SimpleNamespace(inbox_path=tmp_path / "Inbox", cabinet_path=Path(r"\\server\share\cab"))
    monkeypatch.setattr(app.state.settings, "load", lambda: unc_settings)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        resp_unc = await client.post("/api/open-folder", headers=await csrf_headers(client))
    assert resp_unc.status_code == 400
    assert popen.call_count == 0

    # macOS .app bundle check
    monkeypatch.setattr(api_mod.sys, "platform", "darwin")
    app_bundle = tmp_path / "Evil.app"
    app_settings = SimpleNamespace(inbox_path=tmp_path / "Inbox", cabinet_path=app_bundle)
    monkeypatch.setattr(app.state.settings, "load", lambda: app_settings)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        resp_app = await client.post("/api/open-folder", headers=await csrf_headers(client))
    assert resp_app.status_code == 400
    assert popen.call_count == 0


def test_mbox_cli_sanitizes_ansi_control_sequences_on_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    source = tmp_path / "sample.mbox"
    source.write_text("", encoding="utf-8")
    evil_item = SimpleNamespace(
        source="bad\x1b[31mname\r\n.eml",
        output=None,
        success=False,
        mbox={"index": 1},
        diagnostics=None,
        error={"code": "bad\x1b[2J", "message": "boom\x1b]52;c;evil\x07line"},
    )
    def _fake_convert(*_args, **_kwargs):
        yield evil_item

    monkeypatch.setattr(mbox_cli_mod, "convert_mbox", _fake_convert)

    rc = mbox_cli_mod.run_mbox(
        source, output=str(tmp_path / "out"), options=ConvertOptions(report=False),
    )

    assert rc == 1
    stderr = capsys.readouterr().err
    assert "\x1b" not in stderr
    assert "\x07" not in stderr


def test_watch_recent_paths_evicts_lru_and_tracks_upload_keys(tmp_path: Path) -> None:
    watcher = WatchManager(browser=FilesystemBrowser(root=tmp_path), max_recent_paths=2)
    p1 = tmp_path / "one.eml"
    p2 = tmp_path / "two.eml"
    p3 = tmp_path / "three.eml"

    watcher._remember_recent_path(p1)
    watcher._remember_recent_path(p2)
    watcher._remember_recent_path(p1)  # refresh p1 so p2 is oldest
    watcher._remember_recent_path(p3)

    assert list(watcher._recent_paths.keys()) == [p1, p3]

    with watcher.reserve_upload(p1):
        assert watcher._is_reserved_upload(watcher._key(p1))
        assert not watcher._is_reserved_upload(watcher._key(p2))
    assert not watcher._is_reserved_upload(watcher._key(p1))


@pytest.mark.anyio
async def test_job_manager_eml_executor_is_lazy_and_shuts_down(tmp_path: Path) -> None:
    manager = JobManager(
        worker_count=2, inbox_root=tmp_path / "Inbox", cabinet_root=tmp_path / "Cabinet",
    )
    assert manager._eml_executor is None
    executor = manager._get_eml_executor()
    assert manager._eml_executor is executor
    await manager.shutdown_all_jobs()
    assert manager._eml_executor is None


@pytest.mark.anyio
async def test_import_timeout_upload_reader_raises_timeout_error() -> None:
    class _StallingReader:
        async def read(self, _size: int = -1) -> bytes:
            await asyncio.sleep(5)
            return b""

    reader = api_routes_mod._TimeoutUploadReader(_StallingReader(), timeout_seconds=0.01)
    with pytest.raises(TimeoutError):
        await reader.read(1024)
