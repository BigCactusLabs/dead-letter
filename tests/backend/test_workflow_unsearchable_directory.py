import asyncio
import json
import os

import pytest
from httpx import ASGITransport, AsyncClient

from dead_letter.backend.api import create_app
from dead_letter.backend.filesystem import FilesystemBrowser
from dead_letter.backend.settings import SettingsStore, WorkflowSettings, path_is_within
from dead_letter.backend.watch import WatchManager


@pytest.fixture
def locked(tmp_path):
    if os.name == "nt" or os.geteuid() == 0:
        pytest.skip("requires POSIX directory search permissions for a non-root user")
    folder = tmp_path / "Inbox" / "shared"
    child = folder / "child"
    child.mkdir(parents=True)
    original_mode = folder.stat().st_mode
    folder.chmod(0o644)
    try:
        try:
            child.stat()
        except PermissionError:
            pass
        else:
            pytest.skip("this filesystem permits searching a directory with mode 0644")
        yield folder
    finally:
        folder.chmod(original_mode)


def test_containment_with_unsearchable_candidate_ancestor(locked, tmp_path):
    alias = tmp_path / "alias"
    alias.symlink_to(locked, target_is_directory=True)
    candidate = locked / "child" / "mail.eml"
    assert path_is_within(candidate, alias)
    assert not path_is_within(candidate, tmp_path / "other")


def test_containment_with_unsearchable_root_anchor(locked, tmp_path):
    alias = tmp_path / "alias"
    alias.symlink_to(locked, target_is_directory=True)
    root = locked / "child"
    assert path_is_within(alias / "child" / "mail.eml", root)
    assert not path_is_within(alias / "different" / "mail.eml", root)


@pytest.mark.skipif(os.name == "nt", reason="requires POSIX symlinks")
def test_containment_skips_symlink_loop_on_either_side(tmp_path):
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    root = tmp_path / "Cabinet"
    root.mkdir()
    assert not path_is_within(loop / "child", root)
    assert not path_is_within(root, loop / "child")


def test_load_settings_with_unsearchable_cabinet_ancestor(locked, tmp_path):
    inbox = tmp_path / "incoming"
    inbox.mkdir()
    cabinet = locked / "child" / "Cabinet"
    store = SettingsStore(tmp_path / "settings.json")
    store.path.write_text(json.dumps({"inbox_path": str(inbox), "cabinet_path": str(cabinet)}))
    assert store.load() == WorkflowSettings(inbox, cabinet)


def test_load_still_rejects_regular_file_beside_unsearchable_folder(locked, tmp_path):
    cabinet = tmp_path / "not-a-directory"
    cabinet.touch()
    store = SettingsStore(tmp_path / "settings.json")
    store.path.write_text(json.dumps({"inbox_path": str(locked / "child"), "cabinet_path": str(cabinet)}))
    assert store.load() is None


@pytest.mark.parametrize("endpoint", ["watch", "jobs"])
@pytest.mark.anyio
async def test_convert_readable_sibling_of_unsearchable_directory(locked, tmp_path, endpoint, monkeypatch):
    # Exercise startup discovery without racing live filesystem notifications
    # or permission errors from the OS event backend.
    async def no_arrivals(directory, *, stop_event, **kwargs):
        yield set()
        await stop_event.wait()

    monkeypatch.setattr("dead_letter.backend.watch.awatch", no_arrivals)
    inbox = locked.parent
    cabinet = tmp_path / "Cabinet"
    source = inbox / "ok.eml"
    payload = b"Subject: synthetic\n\nreadable"
    source.write_bytes(payload)
    browser = FilesystemBrowser(root=tmp_path)
    watcher = WatchManager(browser=browser, stable_poll_interval=0.001)
    app = create_app(browser=browser, settings_path=tmp_path / "settings.json", watch_manager=watcher)
    app.state.settings.save(inbox_path=inbox, cabinet_path=cabinet)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        client.headers["x-dead-letter-csrf"] = (await client.get("/api/session")).json()["csrf_token"]
        try:
            if endpoint == "watch":
                response = await client.post("/api/watch", json={"path": str(inbox)})
                assert response.status_code == 200
                assert response.json()["active"]
                async with asyncio.timeout(3):
                    while watcher.status().latest_job_id is None:
                        await asyncio.sleep(0.01)
                job_id = watcher.status().latest_job_id
            else:
                response = await client.post("/api/jobs", json={"mode": "directory", "input_path": str(inbox)})
                assert response.status_code == 202
                job_id = response.json()["id"]
            job = await app.state.job_manager.wait_for_terminal(job_id)
            assert job.status == "succeeded"
            assert job.summary.written == 1
            assert not source.exists()
            assert (cabinet / "ok" / "ok.eml").read_bytes() == payload
            if endpoint == "watch":
                status = watcher.status()
                assert status.active
                assert status.failed_events == 0
        finally:
            await watcher.stop()
