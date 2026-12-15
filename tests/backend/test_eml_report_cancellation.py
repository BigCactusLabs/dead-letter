import json
from threading import Event

import pytest
from fastapi.testclient import TestClient

from dead_letter.backend import jobs
from dead_letter.backend.api import create_app


@pytest.mark.parametrize("phase", ["conversion", "writing", "published"])
def test_eml_report_and_terminal_status_share_cancel_decision(tmp_path, monkeypatch, phase):
    reached, release = Event(), Event()
    name = "run_bundle_conversion" if phase == "conversion" else "_build_and_write_report"
    original = getattr(jobs, name)

    def pause(*args, **kwargs):
        if phase == "published":
            result = original(*args, **kwargs)
        reached.set()
        assert release.wait(5)
        if phase == "published":
            return result
        return original(*args, **kwargs)

    monkeypatch.setattr(jobs, name, pause)
    app = create_app(settings_path=tmp_path / "settings.json")
    inbox = tmp_path / "Inbox"
    app.state.settings.save(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")
    source = inbox / "test.eml"
    source.write_bytes(b"Subject: synthetic\n\nmail")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        client.headers["x-dead-letter-csrf"] = client.get("/api/session").json()["csrf_token"]
        job_id = client.post("/api/jobs", json={
            "mode": "file", "input_path": str(source), "options": {"report": True},
        }).json()["id"]
        try:
            assert reached.wait(5)
            response = client.post(f"/api/jobs/{job_id}/cancel")
        finally:
            release.set()
        final = client.portal.call(app.state.job_manager.wait_for_terminal, job_id)
        snapshot = client.get(f"/api/jobs/{job_id}").json()
    accepted = phase == "conversion"
    assert response.status_code == (202 if accepted else 409)
    assert snapshot["cancel_requested"] is accepted
    assert final.status == ("cancelled" if accepted else "succeeded")
    assert json.loads((tmp_path / "Cabinet" / f".dead-letter-report-{job_id}.json").read_text())["job"]["status"] == snapshot["status"] == final.status
