"""Error-envelope and rollback regressions for EML imports."""

import pytest
from fastapi.testclient import TestClient

from dead_letter.backend import api

EML = b"From: a@example.com\r\nSubject: Test\r\n\r\nBody\r\n"


@pytest.fixture
def import_client(tmp_path):
    app = api.create_app(settings_path=tmp_path / "settings.json")
    with TestClient(app, base_url="http://127.0.0.1", raise_server_exceptions=False) as client:
        client.headers["x-dead-letter-csrf"] = client.get("/api/session").json()["csrf_token"]
        response = client.put("/api/settings", json={
            "inbox_path": str(tmp_path / "Inbox"), "cabinet_path": str(tmp_path / "Cabinet"),
        })
        assert response.status_code == 200
        yield app, client


@pytest.mark.parametrize(("route", "field"), [("import", "file"), ("import-batch", "files")])
@pytest.mark.parametrize("control", [b"\x00", b"\x1b", b"\x7f"])
def test_import_rejects_filename_controls(import_client, tmp_path, route, field, control):
    _, client = import_client
    names = [b"good.eml"] if route == "import-batch" else []
    names.append(b"bad" + control + b"name.eml")
    body = b"".join(
        b'--B\r\nContent-Disposition: form-data; name="' + field.encode()
        + b'"; filename="' + name + b'"\r\nContent-Type: message/rfc822\r\n\r\n'
        + EML + b"\r\n"
        for name in names
    ) + b"--B--\r\n"
    response = client.post(
        f"/api/{route}", content=body, headers={"content-type": "multipart/form-data; boundary=B"},
    )

    assert response.status_code == 400
    assert response.json()["errors"][0]["code"] == "invalid_request"
    assert list((tmp_path / "Inbox").iterdir()) == []


def test_batch_unexpected_admission_failure_removes_staged_files(import_client, tmp_path, monkeypatch):
    app, client = import_client
    inbox = tmp_path / "Inbox"
    existing = inbox / "existing.eml"
    existing.write_bytes(EML)

    async def fail_admission(request, *, origin):
        assert origin == "import"
        assert (inbox / request.input_path / "good.eml").read_bytes() == EML
        raise ValueError("synthetic admission failure")

    monkeypatch.setattr(app.state.job_manager, "create_job", fail_admission)
    response = client.post("/api/import-batch", files={"files": ("good.eml", EML)})

    assert list(inbox.iterdir()) == [existing]
    assert existing.read_bytes() == EML
    assert response.status_code == 500
    assert response.json()["errors"][0]["code"] == "backend_error"


def test_batch_staging_name_collision_leaves_existing_directory(import_client, tmp_path, monkeypatch):
    _, client = import_client
    batch = tmp_path / "Inbox" / "_batch-fixed"
    batch.mkdir()
    existing = batch / "existing.eml"
    existing.write_bytes(EML)
    monkeypatch.setattr(api, "uuid4", lambda: "fixed")

    response = client.post("/api/import-batch", files={"files": ("good.eml", EML)})

    assert response.status_code == 500
    assert response.json()["errors"][0]["code"] == "backend_error"
    assert list(batch.iterdir()) == [existing]
    assert existing.read_bytes() == EML


@pytest.mark.parametrize("route", ["import", "import-batch"])
@pytest.mark.parametrize(("limit", "status"), [(None, 400), (16, 413)])
def test_import_body_errors_use_error_envelope(tmp_path, monkeypatch, route, limit, status):
    if limit is not None:
        monkeypatch.setattr(api, "_MAX_API_BODY_BYTES", limit)
    app = api.create_app(settings_path=tmp_path / "settings.json")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        token = client.get("/api/session").json()["csrf_token"]
        response = client.post(
            f"/api/{route}", content=EML,
            headers={"content-type": "multipart/form-data", "x-dead-letter-csrf": token},
        )

    assert response.status_code == status
    assert response.json()["errors"][0]["code"] == "invalid_request"
