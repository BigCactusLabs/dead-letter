"""Terminal EML jobs release per-file working data without changing what readers see (#317 part 2)."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from dead_letter import __version__
import dead_letter.backend.jobs as jobs_mod
import dead_letter.core.report as report_mod
from dead_letter.backend.api import create_app
from dead_letter.backend.filesystem import FilesystemBrowser
from dead_letter.backend.jobs import TERMINAL_STATUSES, JobManager
from dead_letter.backend.schemas import JobCreateRequest, JobOptions
from dead_letter.core.types import BundleResult

GOLDEN = Path(__file__).resolve().parent / "fixtures" / "job_terminal_responses.json"


def _fake_bundle(cabinet: Path, gate: dict[str, threading.Event]):
    """Succeeds, fails or raises by file stem; a stem listed in gate waits for its event."""

    def fake(path: str | Path, **_kwargs: object) -> BundleResult:
        src = Path(path)
        if src.stem in gate:
            gate[src.stem].wait(timeout=5)
        if src.stem.startswith("raise"):
            raise RuntimeError(f"backend blew up on {src.name}")
        if src.stem.startswith("bad"):
            return BundleResult(
                source=src, bundle=None, markdown=None, source_artifact=None, attachments=[],
                success=False, error="conversion failed", dry_run=False, error_code="html_markdown_failed",
            )
        bundle = cabinet / src.stem
        bundle.mkdir(parents=True, exist_ok=True)
        markdown = bundle / "message.md"
        markdown.write_text("ok", encoding="utf-8")
        src.unlink()
        return BundleResult(
            source=src, bundle=bundle, markdown=markdown, source_artifact=bundle / src.name,
            attachments=[], success=True, error=None, dry_run=False,
        )

    return fake


def _normalize(value: object, *, tmp: str, ids: dict[str, str]) -> object:
    if isinstance(value, dict):
        out: dict[str, object] = {}
        for key, item in value.items():
            if key in {"created_at", "started_at", "finished_at"} and item is not None:
                out[key] = "<time>"
            elif key == "duration_ms":
                out[key] = "<duration>"
            elif key == "generator" and isinstance(item, dict) and item.get("version") == __version__:
                out[key] = _normalize({**item, "version": "<version>"}, tmp=tmp, ids=ids)
            else:
                out[key] = _normalize(item, tmp=tmp, ids=ids)
        return out
    if isinstance(value, list):
        return [_normalize(item, tmp=tmp, ids=ids) for item in value]
    if isinstance(value, str):
        for job_id, label in ids.items():
            value = value.replace(job_id, label)
        if tmp in value:
            # Path-valued fields: compare with the golden copy's separators on every OS.
            value = value.replace(tmp, "<tmp>").replace("\\", "/")
        return value
    return value


def _tree(base: Path, names: list[str]) -> Path:
    base.mkdir(parents=True)
    for name in names:
        (base / f"{name}.eml").write_text("x", encoding="utf-8")
    return base


async def _run_scenarios(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[JobManager, dict[str, str], object]:
    inbox = tmp_path / "Inbox"
    cabinet = tmp_path / "Cabinet"
    gate = {"a2-slow": threading.Event()}
    monkeypatch.setattr(jobs_mod, "core_convert_to_bundle", _fake_bundle(cabinet, gate))
    manager = JobManager(worker_count=1, inbox_root=inbox, cabinet_root=cabinet)
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path), settings_path=tmp_path / "settings.json", manager=manager,
    )
    app.state.settings.save(inbox_path=inbox, cabinet_path=cabinet)
    report = JobOptions(report=True)
    ids: dict[str, str] = {}

    async def start(label: str, mode: str, path: Path, options: JobOptions) -> str:
        created = await manager.create_job(JobCreateRequest(mode=mode, input_path=str(path), options=options))
        ids[created.id] = f"<{label}>"
        return created.id

    succeeded = await start("succeeded", "directory", _tree(tmp_path / "s", ["one", "two"]), report)
    await manager.wait_for_terminal(succeeded)
    with_errors = await start("with_errors", "directory", _tree(tmp_path / "e", ["bad1", "good", "raise1"]), report)
    await manager.wait_for_terminal(with_errors)
    file_failed = await start("file_failed", "file", _tree(tmp_path / "f", ["bad2"]) / "bad2.eml", report)
    await manager.wait_for_terminal(file_failed)
    no_report = await start("no_report", "directory", _tree(tmp_path / "n", ["three", "bad3"]), JobOptions())
    await manager.wait_for_terminal(no_report)

    running_cancel = await start("running_cancel", "directory", _tree(tmp_path / "c", ["a2-slow", "b2", "c2"]), report)
    while (await manager.get_job(running_cancel)).progress.current is None:
        await asyncio.sleep(0.005)
    assert (await manager.cancel_job(running_cancel)).accepted
    gate["a2-slow"].set()
    await manager.wait_for_terminal(running_cancel)

    queued_cancel = await start("queued_cancel", "directory", _tree(tmp_path / "q", ["x", "y"]), report)
    assert (await manager.cancel_job(queued_cancel)).accepted
    await manager.wait_for_terminal(queued_cancel)
    await asyncio.sleep(0.05)
    return manager, ids, app


async def _collect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[JobManager, dict[str, str], dict]:
    manager, ids, app = await _run_scenarios(tmp_path, monkeypatch)
    tmp = str(tmp_path.resolve())
    collected: dict[str, object] = {"jobs": {}, "reports": {}}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        for job_id, label in ids.items():
            response = await client.get(f"/api/jobs/{job_id}")
            collected["jobs"][label] = {
                "status_code": response.status_code, "body": _normalize(response.json(), tmp=tmp, ids=ids),
            }
        history = await client.get("/api/jobs/history", params={"limit": 200})
        collected["history"] = _normalize(history.json(), tmp=tmp, ids=ids)
    for job_id, label in ids.items():
        report_file = tmp_path / "Cabinet" / f".dead-letter-report-{job_id}.json"
        if report_file.exists():
            raw = report_file.read_text(encoding="utf-8")
            collected["reports"][label] = _normalize(json.loads(raw), tmp=tmp, ids=ids)
            # Byte layout: only the volatile values differ from the golden copy.
            assert raw == json.dumps(json.loads(raw), ensure_ascii=False, indent=2) + "\n"
    return manager, ids, collected


@pytest.mark.anyio
async def test_terminal_responses_and_reports_match_pre_change_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _manager, _ids, collected = await _collect(tmp_path, monkeypatch)

    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    history = collected.pop("history")
    golden_history = golden.pop("history")
    # History order among jobs that finished in the same clock tick is not stable; compare by id.
    assert golden_history["totals"] == history["totals"]
    assert sorted(golden_history["jobs"], key=lambda job: job["id"]) == sorted(history["jobs"], key=lambda job: job["id"])
    assert collected == golden


@pytest.mark.anyio
async def test_every_terminal_path_releases_files_and_report_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, ids, _app = await _run_scenarios(tmp_path, monkeypatch)

    assert set(ids.values()) == {
        "<succeeded>", "<with_errors>", "<file_failed>", "<no_report>", "<running_cancel>", "<queued_cancel>",
    }
    for job_id, label in ids.items():
        record = manager._jobs[job_id]
        assert record.status in TERMINAL_STATUSES, label
        assert record.files == [], label
        assert record.report_entries == [], label


@pytest.mark.anyio
async def test_run_failure_path_releases_working_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    inbox = tmp_path / "Inbox"
    cabinet = tmp_path / "Cabinet"
    monkeypatch.setattr(jobs_mod, "core_convert_to_bundle", _fake_bundle(cabinet, {}))
    manager = JobManager(worker_count=1, inbox_root=inbox, cabinet_root=cabinet)
    source = _tree(tmp_path / "in", ["one"])

    def broken_report_source(*_args: object, **_kwargs: object) -> str:
        raise ValueError("report source failed")

    # An exception outside the per-file guard ends the worker group: the job-failure path.
    monkeypatch.setattr(jobs_mod, "report_source_for_path", broken_report_source)
    created = await manager.create_job(
        JobCreateRequest(mode="directory", input_path=str(source), options=JobOptions(report=True)),
    )
    terminal = await manager.wait_for_terminal(created.id)

    assert terminal.status == "completed_with_errors"
    assert [error.code for error in terminal.errors] == ["job_failure"]
    assert manager._jobs[created.id].files == []
    assert manager._jobs[created.id].report_entries == []


@pytest.mark.anyio
async def test_report_is_built_off_loop_without_lock_and_present_when_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    inbox = tmp_path / "Inbox"
    cabinet = tmp_path / "Cabinet"
    monkeypatch.setattr(jobs_mod, "core_convert_to_bundle", _fake_bundle(cabinet, {}))
    manager = JobManager(worker_count=1, inbox_root=inbox, cabinet_root=cabinet)
    loop_thread = threading.get_ident()
    seen: dict[str, object] = {}
    real_build = report_mod.build_report
    real_write = report_mod.write_report

    def spying_build(**kwargs: object):
        seen["build_locked"] = manager._lock.locked()
        seen["build_on_loop"] = threading.get_ident() == loop_thread
        return real_build(**kwargs)

    def spying_write(*args: object, **kwargs: object):
        seen["write_locked"] = manager._lock.locked()
        seen["status_at_write"] = next(iter(manager._jobs.values())).status
        return real_write(*args, **kwargs)

    monkeypatch.setattr(report_mod, "build_report", spying_build)
    monkeypatch.setattr(report_mod, "write_report", spying_write)
    created = await manager.create_job(
        JobCreateRequest(
            mode="directory", input_path=str(_tree(tmp_path / "in", ["one", "two"])), options=JobOptions(report=True),
        ),
    )

    observed: list[tuple[str, str | None]] = []
    while True:
        snapshot = await manager.get_job(created.id)
        observed.append((snapshot.status, snapshot.report_path))
        if snapshot.status in TERMINAL_STATUSES:
            break
        await asyncio.sleep(0)

    assert seen == {"build_locked": False, "build_on_loop": False, "write_locked": False, "status_at_write": "running"}
    # No poll sees a terminal job without its report path.
    assert all(path is not None for status, path in observed if status in TERMINAL_STATUSES)
    assert Path(observed[-1][1]).is_file()
