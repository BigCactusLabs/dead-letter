"""Damaged MBOX job descriptors never fail the resumable listing (#402)."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from dead_letter.backend import mbox_jobs
from dead_letter.backend.api import create_app
from dead_letter.backend.filesystem import FilesystemBrowser
from dead_letter.backend.mbox_jobs import MBOX_JOB_DESCRIPTOR

MBOX = b"From x Mon Jan  1 00:00:00 2024\nSubject: s\n\nbody\n"


def _setup(tmp_path: Path):
    cabinet = tmp_path / "Cabinet"
    app = create_app(browser=FilesystemBrowser(root=tmp_path), settings_path=tmp_path / "settings.json", worker_count=1)
    app.state.settings.save(inbox_path=tmp_path / "Inbox", cabinet_path=cabinet)
    source = tmp_path / "a.mbox"
    source.write_bytes(MBOX)
    return app, cabinet, source


def _descriptor(mbox: Path, /, **overrides: object) -> dict[str, object]:
    st = mbox.stat()
    payload: dict[str, object] = {
        "schema_version": 1, "origin": "manual", "input_path": "a.mbox", "source": str(mbox),
        "identity": [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns], "options": {},
        "state": "cancelled", "resume_supported": True, "resumable": True,
        "updated_at": "2026-12-01T00:00:00Z",
    }
    payload.update(overrides)
    return payload


def _write(cabinet: Path, payload: dict[str, object], *, raw: str | None = None) -> str:
    job_id = uuid.uuid4().hex
    folder = cabinet / f"mbox-{job_id}"
    folder.mkdir(parents=True)
    text = raw if raw is not None else json.dumps({**payload, "job_id": job_id})
    (folder / MBOX_JOB_DESCRIPTOR).write_text(text.replace("JOB_ID", job_id), encoding="utf-8")
    return job_id


async def _listing(app) -> tuple[int, str, list[dict]]:
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://127.0.0.1:8765",
    ) as client:
        response = await client.get("/api/mbox/resumable")
    jobs = response.json()["jobs"] if response.status_code == 200 else []
    return response.status_code, response.headers["content-type"], jobs


DAMAGED = {
    "naive_updated_at": {"updated_at": "2026-12-02T00:00:00"},
    "date_only_updated_at": {"updated_at": "2026-12-02"},
    "overflowing_updated_at": {"updated_at": 10**20},
    "string_updated_at": {"updated_at": "yesterday"},
    "source_with_nul": {"source_suffix": "\x00x"},
    "source_with_overlong_component": {"source_suffix": "/" + "x" * 5000},
    "source_with_overlong_name": {"source_suffix": "x" * 300},
    "identity_too_short": {"identity": [1, 2, 3]},
    "identity_strings": {"identity": ["a", "b", "c", "d"]},
    "identity_huge_ints": {"identity": [2**80, 2**80, 2**80, 2**80]},
    "identity_negative": {"identity": [-1, -1, -1, -1]},
    "records_processed_negative": {"records_processed": -1},
    "records_processed_string": {"records_processed": "many"},
    "state_unknown": {"state": "paused"},
    "options_unknown_key": {"options": {"delete_eml": True}},
    "member_control_chars": {"options": {"member": "a\x01b"}},
    "source_empty": {"source": ""},
    "source_not_a_string": {"source": 7},
    "source_directory": {"source": "/"},
}


@pytest.mark.anyio
@pytest.mark.parametrize("variant", sorted(DAMAGED))
async def test_one_damaged_descriptor_is_left_out_of_the_listing(tmp_path: Path, variant: str) -> None:
    app, cabinet, source = _setup(tmp_path)
    valid = _write(cabinet, _descriptor(source))
    overrides = dict(DAMAGED[variant])
    suffix = overrides.pop("source_suffix", None)
    if suffix is not None:
        overrides["source"] = str(source) + str(suffix)
    _write(cabinet, _descriptor(source, **overrides))

    status, content_type, jobs = await _listing(app)

    assert (status, content_type) == (200, "application/json")
    assert [job["id"] for job in jobs] == [valid]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "raw",
    [
        '{"job_id": "JOB_ID", "source": "\\ud800"',  # truncated JSON
        '{"schema_version": 1, "job_id": "JOB_ID", "source": "a\\ud800.mbox"}',  # lone surrogate escape
        "[]",
        "null",
    ],
    ids=["truncated", "lone_surrogate", "array", "null"],
)
async def test_unparseable_descriptor_is_left_out_of_the_listing(tmp_path: Path, raw: str) -> None:
    app, cabinet, source = _setup(tmp_path)
    valid = _write(cabinet, _descriptor(source))
    _write(cabinet, {}, raw=raw)

    status, _content_type, jobs = await _listing(app)

    assert status == 200
    assert [job["id"] for job in jobs] == [valid]


@pytest.mark.anyio
async def test_extreme_aware_times_and_counts_are_listed_newest_first(tmp_path: Path) -> None:
    app, cabinet, source = _setup(tmp_path)
    oldest = _write(cabinet, _descriptor(source, updated_at="0001-01-01T00:00:00+23:59"))
    newest = _write(cabinet, _descriptor(source, updated_at="9999-12-31T23:59:00-23:59", records_processed=2**80))
    middle = _write(cabinet, _descriptor(source, updated_at="2026-12-01T00:00:00Z"))

    status, _content_type, jobs = await _listing(app)

    assert status == 200
    assert [job["id"] for job in jobs] == [newest, middle, oldest]
    assert jobs[0]["records_processed"] == 2**80


def test_naive_updated_at_fails_descriptor_validation(tmp_path: Path) -> None:
    _app, cabinet, source = _setup(tmp_path)
    job_id = _write(cabinet, _descriptor(source, updated_at="2026-12-02T00:00:00"))

    assert mbox_jobs.read_job_descriptor(cabinet / f"mbox-{job_id}") is None


@pytest.mark.anyio
async def test_resume_of_naive_descriptor_is_unknown_job(tmp_path: Path) -> None:
    app, cabinet, source = _setup(tmp_path)
    job_id = _write(cabinet, _descriptor(source, updated_at="2026-12-02T00:00:00"))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        session = (await client.get("/api/session")).json()["csrf_token"]
        response = await client.post(f"/api/mbox/jobs/{job_id}/resume", headers={"X-Dead-Letter-CSRF": session})

    assert response.status_code == 404
    assert response.json()["errors"][0]["message"] == "unknown job"


def test_source_matches_is_false_for_a_path_the_os_refuses(tmp_path: Path) -> None:
    _app, cabinet, source = _setup(tmp_path)
    for refused in (str(source) + "\x00x", str(source) + "/" + "x" * 5000):
        descriptor = mbox_jobs.MboxJobDescriptor.model_validate(
            {**_descriptor(source), "job_id": "a" * 32, "source": refused[:4096]},
        )
        assert mbox_jobs._source_matches(descriptor) is False
