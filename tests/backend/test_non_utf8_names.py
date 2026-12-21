"""Success responses render file names that are not valid UTF-8 (#407).

POSIX names are bytes; Python reads an undecodable byte as a surrogate escape
(U+DC80..U+DCFF), which no JSON response can encode.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from dead_letter.backend import api
from dead_letter.backend.api import create_app
from dead_letter.backend.filesystem import FilesystemBrowser, FsEntry
from dead_letter.backend.jobs import TERMINAL_STATUSES
from dead_letter.backend.schemas import (
    AggregateTotals,
    BatchImportStartResponse,
    FsEntryResponse,
    FsListResponse,
    ImportStartResponse,
    JobCreateResponse,
    JobStatusResponse,
    MboxProgress,
    MboxResumableJob,
    OpenFolderResponse,
    OutputLocation,
    Progress,
    SettingsResponse,
    Summary,
    WatchStatusResponse,
)
from dead_letter.backend.settings import WorkflowSettings
from dead_letter.backend.watch import WatchStatus

from .helpers import csrf_headers

EML = b"From: alice@example.com\nSubject: hi\n\nhello\n"
RAW = "/mail/caf\udce9"  # what os.fsdecode(b"/mail/caf\xe9") returns on POSIX
SHOWN = "/mail/caf\\udce9"
NOW = datetime(2026, 1, 2, tzinfo=UTC)


def _location() -> OutputLocation:
    return OutputLocation(strategy="cabinet", cabinet_path=RAW, bundle_path=RAW, job_path=RAW)


def _job() -> JobStatusResponse:
    return JobStatusResponse(
        id="job", status="running", output_location=_location(), cancel_requested=False,
        progress=Progress(total=1, current=RAW), mbox=MboxProgress(source_path=RAW, bytes_total=1),
        summary=Summary(), errors=[], report_path=RAW, created_at=NOW, started_at=None, finished_at=None,
    )


def _resumable() -> MboxResumableJob:
    return MboxResumableJob(
        id="job", origin="manual", source_name=RAW, reason="cancelled", updated_at=NOW, job_path=RAW,
    )


def _app(root: Path):
    app = create_app(browser=FilesystemBrowser(root=root), settings_path=root / "settings.json", worker_count=1)
    app.state.settings.save(inbox_path=root / "Inbox", cabinet_path=root / "Cabinet")
    return app


def _client(app) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://127.0.0.1:8765",
    )


SHOWN_LOCATION = {"strategy": "cabinet", "cabinet_path": SHOWN, "bundle_path": SHOWN, "job_path": SHOWN}


@pytest.mark.parametrize(("model", "expected"), [
    (FsListResponse(path=RAW, entries=[
        FsEntryResponse(name=RAW, path=RAW, input_path=RAW, type="file", size=0, modified="x"),
        FsEntryResponse(name=SHOWN, path=SHOWN, input_path=SHOWN, type="file", size=0, modified="x"),
    ]), {"path": SHOWN, "entries": [
        {"name": SHOWN, "path": SHOWN, "input_path": None, "type": "file", "size": 0, "modified": "x"},
        # A sibling really named with those six characters keeps its exact path.
        {"name": SHOWN, "path": SHOWN, "input_path": SHOWN, "type": "file", "size": 0, "modified": "x"},
    ]}),
    (JobCreateResponse(id="j", status="queued", output_location=_location()), {"output_location": SHOWN_LOCATION}),
    (ImportStartResponse(imported_path=RAW, id="j", status="queued", output_location=_location()),
     {"imported_path": SHOWN, "output_location": SHOWN_LOCATION}),
    (BatchImportStartResponse(imported_paths=[RAW, "/ok"], id="j", status="queued", output_location=_location()),
     {"imported_paths": [SHOWN, "/ok"], "output_location": SHOWN_LOCATION}),
    (WatchStatusResponse(active=True, path=RAW), {"path": SHOWN}),
    (SettingsResponse(configured=True, inbox_path=RAW, cabinet_path=RAW),
     {"inbox_path": SHOWN, "cabinet_path": SHOWN}),
    (OpenFolderResponse(path=RAW), {"path": SHOWN}),
    (_resumable(), {"source_name": SHOWN, "job_path": SHOWN}),
], ids=lambda value: type(value).__name__)
def test_response_models_show_disk_names_in_the_escaped_form(model, expected: dict) -> None:
    for payload in (json.loads(model.model_dump_json()), model.model_dump(mode="json")):
        assert {key: payload[key] for key in expected} == expected


def test_values_stay_exact_until_the_response_is_rendered() -> None:
    job = _job().model_copy(deep=True)
    # Job records assign to these models while they run.
    job.output_location.bundle_path = RAW + "/new"
    job.progress.current = RAW + "/new"

    assert (job.output_location.cabinet_path, job.report_path) == (RAW, RAW)
    assert job.model_dump()["progress"]["current"] == RAW + "/new"
    payload = json.loads(job.model_dump_json())
    assert payload["output_location"]["bundle_path"] == SHOWN + "/new"
    assert payload["progress"]["current"] == SHOWN + "/new"
    assert (payload["mbox"]["source_path"], payload["report_path"]) == (SHOWN, SHOWN)


def test_valid_unicode_and_null_are_unchanged() -> None:
    location = OutputLocation(strategy="cabinet", cabinet_path="/caf\u00e9/\U0001f4e7", bundle_path=None)
    assert json.loads(location.model_dump_json()) == {
        "strategy": "cabinet", "cabinet_path": "/caf\u00e9/\U0001f4e7", "bundle_path": None, "job_path": None,
    }


@pytest.mark.anyio
async def test_get_routes_render_disk_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(tmp_path)
    manager = app.state.job_manager

    async def get_job(_job_id: str) -> JobStatusResponse:
        return _job()

    async def history(limit: int = 50) -> tuple[list[JobStatusResponse], AggregateTotals]:
        return [_job()], AggregateTotals()

    async def resumable() -> list[MboxResumableJob]:
        return [_resumable()]

    entry = FsEntry(name="caf\udce9", path=RAW, input_path=RAW, type="file", size=0, modified="x")
    monkeypatch.setattr(app.state.fs_browser, "list_dir", lambda *_args, **_kwargs: [entry])
    monkeypatch.setattr(manager, "get_job", get_job)
    monkeypatch.setattr(manager, "list_terminal_jobs", history)
    monkeypatch.setattr(manager, "list_resumable_mbox_jobs", resumable)
    monkeypatch.setattr(app.state.watch_manager, "status", lambda: WatchStatus(active=True, path=RAW))

    async with _client(app) as client:
        payloads = {}
        for url in ("/api/fs/list", "/api/jobs/job", "/api/jobs/history", "/api/mbox/resumable", "/api/watch"):
            response = await client.get(url)
            assert (response.status_code, response.headers["content-type"]) == (200, "application/json"), url
            payloads[url] = json.loads(response.content.decode("utf-8"))

        # Settings are read last: this makes every later request see the raw paths.
        raw_settings = WorkflowSettings(inbox_path=Path(RAW), cabinet_path=Path(RAW))
        result = type(app.state.settings.load_result())(settings=raw_settings, error=None)
        monkeypatch.setattr(app.state.settings, "load_result", lambda: result)
        settings = await client.get("/api/settings")

    assert payloads["/api/fs/list"]["entries"][0]["name"] == "caf\\udce9"
    assert payloads["/api/fs/list"]["entries"][0]["input_path"] is None
    assert payloads["/api/jobs/job"]["output_location"] == SHOWN_LOCATION
    assert payloads["/api/jobs/history"]["jobs"][0]["report_path"] == SHOWN
    assert payloads["/api/mbox/resumable"]["jobs"][0]["source_name"] == SHOWN
    assert payloads["/api/watch"]["path"] == SHOWN
    assert settings.json() == {"configured": True, "inbox_path": SHOWN, "cabinet_path": SHOWN}


@pytest.mark.anyio
async def test_upload_response_renders_disk_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(tmp_path)

    async def create(*_args, **_kwargs) -> JobCreateResponse:
        return JobCreateResponse(id="job", status="queued", output_location=_location())

    monkeypatch.setattr(api, "ensure_upload_space", lambda *_args: None)
    monkeypatch.setattr(app.state.job_manager, "create_staged_mbox_job", create)
    async with _client(app) as client:
        headers = {
            **await csrf_headers(client), "content-type": "application/octet-stream",
            "x-dead-letter-filename": "a.mbox", "x-dead-letter-upload-length": "7",
        }
        response = await client.post("/api/mbox/uploads", headers=headers, content=b"From x\n")

    assert response.status_code == 202, response.text
    assert response.json()["output_location"] == SHOWN_LOCATION


@pytest.mark.anyio
async def test_a_real_non_utf8_file_name_is_listed_and_its_job_is_readable(tmp_path: Path) -> None:
    folder = tmp_path / "mail"
    folder.mkdir()
    raw_path = os.path.join(os.fsencode(folder), b"caf\xe9.eml")
    try:
        with open(raw_path, "xb") as handle:
            handle.write(EML)
    except (OSError, UnicodeDecodeError) as exc:
        pytest.skip(f"this filesystem refuses a name that is not valid UTF-8: {exc}")
    if b"caf\xe9.eml" not in os.listdir(os.fsencode(folder)):
        pytest.skip("this filesystem rewrites a name that is not valid UTF-8")
    # A different file whose valid name is what the first one is shown as.
    sibling = folder / "caf\\udce9.eml"
    sibling.write_bytes(EML)

    app = _app(tmp_path)
    async with _client(app) as client:
        headers = await csrf_headers(client)
        listing = await client.get("/api/fs/list", params={"path": "mail", "filter": ".eml"})
        assert listing.status_code == 200
        entries = listing.json()["entries"]
        assert [(entry["name"], entry["path"]) for entry in entries] == [
            ("caf\\udce9.eml", "mail/caf\\udce9.eml"),
        ] * 2
        # Only the sibling can be submitted; the other entry offers no path.
        assert {entry["input_path"] for entry in entries} == {None, str(sibling.resolve())}

        sent_back = await client.post("/api/jobs", headers=headers, json={"mode": "file", "input_path": None})
        assert sent_back.status_code == 400

        started = await client.post(
            "/api/jobs", headers=headers,
            json={"mode": "directory", "input_path": str(folder), "options": {"dry_run": True}},
        )
        assert started.status_code == 202
        job_id = started.json()["id"]
        await app.state.job_manager.wait_for_terminal(job_id)
        for url in (f"/api/jobs/{job_id}", "/api/jobs/history"):
            response = await client.get(url)
            assert response.status_code == 200
            payload = response.json()
            job = payload if "jobs" not in payload else payload["jobs"][0]
            assert job["status"] in TERMINAL_STATUSES and job["progress"]["total"] == 2

    # A dry run left both files in place.
    assert sorted(os.listdir(os.fsencode(folder))) == [b"caf\\udce9.eml", b"caf\xe9.eml"]
