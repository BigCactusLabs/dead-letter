from pathlib import Path

import os

import pytest
from fastapi.testclient import TestClient

from dead_letter.backend.api import create_app
from dead_letter.backend.filesystem import FilesystemBrowser
from dead_letter.backend.settings import validate_workflow_paths


@pytest.fixture
def client(tmp_path):
    app = create_app(settings_path=tmp_path / "settings.json", browser=FilesystemBrowser(root=tmp_path))
    with TestClient(app, base_url="http://127.0.0.1", raise_server_exceptions=False) as client:
        client.headers["x-dead-letter-csrf"] = client.get("/api/session").json()["csrf_token"]
        yield client


def configure(client, inbox, cabinet):
    return client.put("/api/settings", json={"inbox_path": str(inbox), "cabinet_path": str(cabinet)})


@pytest.mark.parametrize("invalid", ["", "relative/mail"])
@pytest.mark.parametrize("field", ["inbox_path", "cabinet_path"])
def test_settings_require_absolute_folders(client, tmp_path, invalid, field, monkeypatch):
    monkeypatch.chdir(tmp_path)
    saved = configure(client, tmp_path / "Inbox", tmp_path / "Cabinet").json()
    folders = {key: saved[key] for key in ("inbox_path", "cabinet_path")}
    folders[field] = invalid
    response = client.put("/api/settings", json=folders)
    assert response.status_code == 400
    assert response.json()["errors"][0]["path"] == field
    assert client.get("/api/settings").json() == saved


def test_settings_accept_home_relative_spelling(tmp_path):
    roots = validate_workflow_paths(inbox_path="~/Mail", cabinet_path=tmp_path / "Cabinet")
    assert roots.inbox_path == (Path.home() / "Mail").resolve()


@pytest.fixture(params=["case", "symlink"])
def alias(tmp_path, request):
    mail = tmp_path / "Mail"
    mail.mkdir()
    if request.param == "case":
        path = tmp_path / "mail"
        if not path.exists():
            pytest.skip("volume has case-sensitive names")
    else:
        path = tmp_path / "shortcut"
        try:
            path.symlink_to(mail, target_is_directory=True)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                pytest.skip("creating symlinks requires Windows symlink privileges")
            raise
    return mail, path


def test_settings_inspect_existing_ancestors_of_missing_paths(client, tmp_path, alias):
    mail, path = alias
    saved = configure(client, tmp_path / "Inbox", tmp_path / "Cabinet").json()
    for inbox, cabinet in (
        (mail, path), (mail, path / "new"), (path / "new", mail),
        (mail / "missing", path / "missing" / "below"),
    ):
        assert configure(client, inbox, cabinet).status_code == 400
        assert client.get("/api/settings").json() == saved


def test_settings_allow_distinct_existing_directories_differing_by_case(client, tmp_path):
    mail = tmp_path / "Mail"
    mail.mkdir()
    other = tmp_path / "mail"
    if other.exists():
        pytest.skip("volume has case-insensitive names")
    other.mkdir()
    assert configure(client, mail, other).status_code == 200


def test_aliased_cabinet_remains_intact_for_file_directory_and_watch(client, tmp_path, alias, monkeypatch):
    mail, path = alias
    cabinet = mail / "Cabinet"
    assert configure(client, tmp_path / "Inbox", cabinet).status_code == 200
    kept = cabinet / "bundle" / "original.eml"
    kept.parent.mkdir()
    payload = b"Subject: saved\n\nsynthetic"
    kept.write_bytes(payload)
    response = client.post("/api/jobs", json={"mode": "file", "input_path": str(path / kept.relative_to(mail))})
    assert response.status_code == 400
    assert "Cabinet sources are not allowed" in response.json()["errors"][0]["message"]
    response = client.post("/api/watch", json={"path": str(path / "Cabinet" / "bundle")})
    assert response.status_code == 400
    assert response.json()["errors"][0]["message"] == "watch target cannot be inside Cabinet"

    source = mail / "new.eml"
    source.write_bytes(b"Subject: new\n\nsynthetic")
    scanned = []
    scandir = os.scandir

    def record_scan(folder):
        scanned.append(Path(folder))
        return scandir(folder)

    monkeypatch.setattr(os, "scandir", record_scan)
    response = client.post("/api/jobs", json={"mode": "directory", "input_path": str(path)})
    assert response.status_code == 202
    job = client.portal.call(client.app.state.job_manager.wait_for_terminal, response.json()["id"])
    assert not any(folder.samefile(cabinet) for folder in scanned)
    assert job.status == "succeeded"
    assert job.progress.total == job.summary.written == 1
    assert not source.exists()
    assert kept.read_bytes() == payload


@pytest.mark.parametrize("path", ["mail\x00box", "bad\x00/../Inbox"])
def test_watch_rejects_nul_in_path(client, tmp_path, path):
    assert configure(client, tmp_path / "Inbox", tmp_path / "Cabinet").status_code == 200
    response = client.post("/api/watch", json={"path": path})
    assert response.status_code == 400
    assert response.json()["errors"][0]["code"] == "invalid_request"
    assert client.get("/api/watch").json()["active"] is False


def test_settings_recheck_case_of_newly_created_folders(client, tmp_path, alias):
    mail, path = alias
    if not (tmp_path / "mail").exists():
        pytest.skip("volume has case-sensitive names")
    saved = configure(client, tmp_path / "Inbox", tmp_path / "Cabinet").json()
    response = configure(client, mail / "New", path / "new" / "Archive")
    assert response.status_code == 400
    assert not (path / "new" / "Archive").exists()
    assert client.get("/api/settings").json() == saved
