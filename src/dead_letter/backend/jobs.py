"""In-memory job orchestration for backend API."""

from __future__ import annotations

import asyncio
import logging
import os
import stat
from contextlib import asynccontextmanager
from contextvars import copy_context
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import uuid4

from dead_letter.backend.mbox_jobs import (
    MboxAdmission,
    MboxBusyError,
    MboxJobDescriptor,
    MboxJobOutcome,
    MboxJobRunner,
    MboxMemberError,
    MboxResumeSourceChangedError,
    MboxResumeUnavailableError,
    admit_mbox_source,
    admit_staged_mbox_source,
    job_owner_active,
    mbox_job_folder,
    read_job_descriptor,
    resume_identity,
    scan_resumable_jobs,
)
from dead_letter.backend.schemas import (
    AggregateTotals,
    ErrorItem,
    JobCancelResponse,
    JobCreateRequest,
    JobCreateResponse,
    JobStatus,
    JobStatusResponse,
    MboxJobCreateRequest,
    MboxResumableJob,
    OutputLocation,
    Progress,
    QualityDiagnostics,
    Summary,
)
from dead_letter.backend.settings import path_is_within
from dead_letter.core import convert_to_bundle as core_convert_to_bundle
from dead_letter.core._pipeline import convert_to_bundle_with_diagnostics as core_convert_to_bundle_with_diagnostics
from dead_letter.core.mime import (
    CandidateChangedError,
    NotRegularFileError,
    is_appledouble_sidecar,
)
from dead_letter.core.types import BundleResult, ConvertOptions

logger = logging.getLogger(__name__)

ALLOWED_TRANSITIONS: dict[JobStatus, set[JobStatus]] = {
    "queued": {"running", "cancelled"},
    "running": {"succeeded", "completed_with_errors", "failed", "cancelled"},
    "succeeded": set(),
    "completed_with_errors": set(),
    "failed": set(),
    "cancelled": set(),
}

TERMINAL_STATUSES: set[JobStatus] = {"succeeded", "completed_with_errors", "failed", "cancelled"}
_DEFAULT_CORE_CONVERT_TO_BUNDLE = core_convert_to_bundle
_RETRY_WITH_HTML_REPAIR = "retry_with_html_repair"
_RETRY_WITH_HTML_FALLBACK = "retry_with_html_fallback"
_HTML_REPAIR_ACTION = {
    "kind": _RETRY_WITH_HTML_REPAIR,
    "label": "Retry with HTML repair",
    "message": "HTML conversion failed in strict mode. Retry this file with the targeted HTML repair enabled.",
}
_HTML_FALLBACK_ACTION = {
    "kind": _RETRY_WITH_HTML_FALLBACK,
    "label": "Retry with plain-text fallback",
    "message": "HTML conversion failed after repair. Retry this file with plain-text fallback enabled.",
}


def _report_filename_for_job(job_id: str) -> str:
    return f".dead-letter-report-{job_id}.json"


@dataclass(slots=True)
class _JobRecord:
    id: str
    request: JobCreateRequest | MboxJobCreateRequest
    files: list[Path]
    cabinet_root: Path
    output_location: OutputLocation
    status: JobStatus = "queued"
    progress: Progress = field(default_factory=Progress)
    summary: Summary = field(default_factory=Summary)
    errors: list[ErrorItem] = field(default_factory=list)
    recovery_actions: list[dict[str, str]] = field(default_factory=list)
    diagnostics: QualityDiagnostics | None = None
    report_entries: list = field(default_factory=list)
    report_path: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    started_at: datetime | None = None
    finished_at: datetime | None = None
    origin: str = "manual"
    cancel_requested: bool = False
    mbox_runner: MboxJobRunner | None = None
    mbox_slot_held: bool = False


@dataclass(slots=True)
class MboxSlotReservation:
    """An archive slot reserved before a job exists, such as during an upload.

    Creating the job transfers the slot to it; otherwise the holder releases it
    with ``JobManager.release_mbox_slot``, which is idempotent.
    """

    held: bool = True


def bundle_result_to_error(result: BundleResult) -> ErrorItem:
    return ErrorItem(
        path=str(result.source),
        code="conversion_error",
        message=result.error or "unknown conversion error",
        stage="core",
    )


def report_source_for_path(path: Path, *, input_path: str, mode: str) -> str:
    if mode == "directory":
        try:
            return path.relative_to(Path(input_path).expanduser().resolve()).as_posix()
        except ValueError:
            pass
    return path.name


def _build_and_write_report(
    job_id: str,
    *,
    entries: list,
    options: dict[str, object],
    job_status: str,
    duration_ms: int,
    input_path: str,
    input_mode: str,
    total: int,
    cabinet_root: Path,
) -> Path | None:
    from dead_letter.core.report import build_report, write_report

    try:
        report_data = build_report(
            entries=entries,
            options=ConvertOptions(**options),
            job_id=job_id,
            job_status=job_status,
            duration_ms=duration_ms,
            input_path=input_path,
            input_mode=input_mode,
            total=total,
        )
    except Exception:
        logger.warning("Report build failed for job %s", job_id, exc_info=True)
        return None
    try:
        return write_report(report_data, cabinet_root, filename=_report_filename_for_job(job_id))
    except Exception:
        logger.warning("Report write failed for job %s", job_id, exc_info=True)
        return None


def run_bundle_conversion(
    path: str | Path,
    *,
    bundle_root: str | Path,
    options: ConvertOptions,
    source_handling: Literal["move", "copy", "delete"],
) -> tuple[BundleResult, dict[str, object] | None]:
    if core_convert_to_bundle is not _DEFAULT_CORE_CONVERT_TO_BUNDLE:
        return (
            core_convert_to_bundle(
                path,
                bundle_root=bundle_root,
                options=options,
                source_handling=source_handling,
            ),
            None,
        )
    return core_convert_to_bundle_with_diagnostics(
        path,
        bundle_root=bundle_root,
        options=options,
        source_handling=source_handling,
    )


class JobManager:
    """Coordinates asynchronous conversion jobs with poll/cancel semantics."""

    def __init__(
        self,
        *,
        worker_count: int = 8,
        max_retained_terminal_jobs: int = 2000,
        max_mbox_jobs: int = 1,
        inbox_root: str | Path | None = None,
        cabinet_root: str | Path | None = None,
    ) -> None:
        self._worker_count = max(1, int(worker_count))
        self._max_retained_terminal_jobs = max(1, int(max_retained_terminal_jobs))
        self._max_mbox_jobs = max(1, int(max_mbox_jobs))
        self._active_mbox_jobs = 0
        # Jobs whose final descriptor write failed; kept apart from the pruned
        # job history so their stale "running" state is never offered.
        self._unrecorded_mbox_jobs: set[str] = set()
        self._mbox_shutting_down = False
        self._inbox_root = Path(inbox_root or (Path.home() / "Inbox")).expanduser().resolve()
        self._cabinet_root = Path(cabinet_root or (Path.home() / "Cabinet")).expanduser().resolve()
        self._jobs: dict[str, _JobRecord] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._mbox_tasks: set[asyncio.Task[None]] = set()
        self._lock = asyncio.Lock()

    @property
    def cabinet_root(self) -> Path:
        return self._cabinet_root

    def update_roots(self, *, inbox_root: str | Path, cabinet_root: str | Path) -> None:
        self._inbox_root = Path(inbox_root).expanduser().resolve()
        self._cabinet_root = Path(cabinet_root).expanduser().resolve()

    async def create_job(self, request: JobCreateRequest, *, origin: str = "manual") -> JobCreateResponse:
        # Capture the root before the scan leaves the loop, so a settings change
        # during the scan cannot give one job two different Cabinets.
        cabinet_root = self._cabinet_root
        files = await asyncio.to_thread(self._resolve_files, request, cabinet_root=cabinet_root)
        job_id = uuid4().hex
        output_location = self._output_location_for_request(request, cabinet_root=cabinet_root)
        record = _JobRecord(
            id=job_id,
            request=request,
            files=files,
            cabinet_root=cabinet_root,
            output_location=output_location,
            progress=Progress(total=len(files), completed=0, failed=0, current=None),
            origin=origin,
        )

        async with self._lock:
            self._jobs[job_id] = record

        task = asyncio.create_task(self._run_job(job_id))
        self._track_task(task, job_id)
        return JobCreateResponse(
            id=job_id,
            status=record.status,
            output_location=record.output_location.model_copy(deep=True),
        )

    async def create_mbox_job(
        self, request: MboxJobCreateRequest, *, source_root: str | Path,
    ) -> JobCreateResponse:
        cabinet_root = self._cabinet_root
        admission = admit_mbox_source(
            request.input_path, source_root=Path(source_root), cabinet_root=cabinet_root,
        )
        return await self._start_mbox_job(request, admission, cabinet_root=cabinet_root)

    async def create_staged_mbox_job(
        self,
        request: MboxJobCreateRequest,
        *,
        staging_root: str | Path,
        reservation: MboxSlotReservation,
    ) -> JobCreateResponse:
        """Start a job for a server-staged upload, holding its reserved slot.

        On any exception the reservation stays with the caller to release.
        """
        cabinet_root = self._cabinet_root
        admission = admit_staged_mbox_source(
            Path(request.input_path), staging_root=Path(staging_root), cabinet_root=cabinet_root,
        )
        return await self._start_mbox_job(
            request, admission, cabinet_root=cabinet_root, reservation=reservation, origin="upload",
        )

    async def resume_mbox_job(self, job_id: str, *, source_root: str | Path) -> JobCreateResponse:
        """Continue a stopped job in its original folder through the core resume journal.

        The source is admitted again with the checks a new job gets, then must
        still have the device, inode, size and mtime recorded when it started.
        """
        cabinet_root = self._cabinet_root
        folder = mbox_job_folder(cabinet_root, job_id)
        async with self._lock:
            self._refuse_active_mbox_job_locked(job_id)
        descriptor = await asyncio.to_thread(read_job_descriptor, folder)
        if descriptor is None:
            # No folder, or one this server did not start as a resumable web job.
            raise KeyError(job_id)
        if descriptor.state == "running" and await asyncio.to_thread(job_owner_active, folder):
            raise MboxResumeUnavailableError("This archive import is still running")
        if descriptor.resume_reason() is None:
            raise MboxResumeUnavailableError(
                "This archive import cannot be resumed; start a new import instead"
            )
        admission = self._readmit_mbox_source(descriptor, source_root=Path(source_root), cabinet_root=cabinet_root)
        request = MboxJobCreateRequest(input_path=descriptor.input_path, options=descriptor.options)
        return await self._start_mbox_job(
            request, admission, cabinet_root=cabinet_root, origin=descriptor.origin, resume_of=descriptor,
        )

    def _readmit_mbox_source(
        self, descriptor: MboxJobDescriptor, *, source_root: Path, cabinet_root: Path,
    ) -> MboxAdmission:
        try:
            if descriptor.origin == "upload":
                from dead_letter.backend.uploads import prepare_staging_dir

                admission = admit_staged_mbox_source(
                    Path(descriptor.source),
                    staging_root=prepare_staging_dir(self._inbox_root),
                    cabinet_root=cabinet_root,
                )
            else:
                admission = admit_mbox_source(
                    descriptor.input_path, source_root=source_root, cabinet_root=cabinet_root,
                )
        except (OSError, ValueError) as exc:
            raise MboxResumeSourceChangedError(
                "The original MBOX source is missing or no longer allowed; start a new import"
            ) from exc
        if (
            not admission.identity[1]
            or not descriptor.identity[1]
            or str(admission.source) != descriptor.source
            or resume_identity(admission.identity) != descriptor.identity
        ):
            raise MboxResumeSourceChangedError(
                "The original MBOX source changed after this import started; start a new import"
            )
        return admission

    def _refuse_active_mbox_job_locked(self, job_id: str) -> None:
        existing = self._jobs.get(job_id)
        if existing is not None and existing.status not in TERMINAL_STATUSES:
            raise MboxResumeUnavailableError("This archive import is still running")
        if job_id in self._unrecorded_mbox_jobs:
            raise MboxResumeUnavailableError(
                "This archive import's stop could not be recorded; start a new import instead"
            )

    async def list_resumable_mbox_jobs(self) -> list[MboxResumableJob]:
        """Stopped jobs in the current Cabinet, including ones from an earlier server process."""
        async with self._lock:
            # Running jobs, and stopped ones whose final state never reached disk.
            active = {
                job_id for job_id, record in self._jobs.items()
                if record.mbox_runner is not None and record.status not in TERMINAL_STATUSES
            } | self._unrecorded_mbox_jobs
        return await asyncio.to_thread(scan_resumable_jobs, self._cabinet_root, active=active)

    async def reserve_mbox_slot(self) -> MboxSlotReservation:
        """Reserve the archive slot that queued and running MBOX jobs share."""
        async with self._lock:
            self._reserve_mbox_slot_locked()
        return MboxSlotReservation()

    def release_mbox_slot(self, reservation: MboxSlotReservation) -> None:
        """Release a reservation that no job took over; later calls do nothing."""
        if reservation.held:
            reservation.held = False
            self._active_mbox_jobs -= 1

    def _reserve_mbox_slot_locked(self) -> None:
        if self._mbox_shutting_down:
            raise MboxBusyError("MBOX jobs are unavailable while the server is shutting down")
        if self._active_mbox_jobs >= self._max_mbox_jobs:
            raise MboxBusyError("All MBOX job slots are in use; wait for an archive job to finish")
        self._active_mbox_jobs += 1

    async def _start_mbox_job(
        self,
        request: MboxJobCreateRequest,
        admission: MboxAdmission,
        *,
        cabinet_root: Path,
        reservation: MboxSlotReservation | None = None,
        origin: Literal["manual", "upload"] = "manual",
        resume_of: MboxJobDescriptor | None = None,
    ) -> JobCreateResponse:
        if request.options.member is not None and admission.source.suffix.lower() == ".mbox":
            raise MboxMemberError("member is only supported for compressed MBOX archives")
        if admission.source.suffix.lower() != ".mbox":
            from dead_letter.backend.uploads import prepare_staging_dir

            prepare_staging_dir(self._inbox_root)
        # A resumed job keeps its id, so it keeps its Cabinet/mbox-<id> folder.
        job_id = resume_of.job_id if resume_of is not None else uuid4().hex
        runner = MboxJobRunner(
            admission=admission, cabinet_root=cabinet_root, job_id=job_id, options=request.options,
            inbox_root=self._inbox_root, origin=origin, input_path=request.input_path, resume_of=resume_of,
        )
        record = _JobRecord(
            id=job_id, request=request.model_copy(deep=True), files=[], cabinet_root=cabinet_root,
            output_location=OutputLocation(
                strategy="cabinet", cabinet_path=str(cabinet_root), job_path=str(runner.output),
            ),
            origin=origin,
            mbox_runner=runner,
        )
        previous: _JobRecord | None = None
        async with self._lock:
            if resume_of is not None:
                self._refuse_active_mbox_job_locked(job_id)
                # A concurrent resume may have run since this request read the
                # descriptor; act only on the stop it saw.
                if await asyncio.to_thread(read_job_descriptor, runner.output) != resume_of:
                    raise MboxResumeUnavailableError(
                        "This archive import changed while resuming; reload and try again"
                    )
                previous = self._jobs.get(job_id)
            if reservation is None:
                # Reserve before the worker can create an output directory or spool.
                self._reserve_mbox_slot_locked()
            elif not reservation.held:
                raise RuntimeError("MBOX slot reservation was already released")
            elif self._mbox_shutting_down:
                raise MboxBusyError("MBOX jobs are unavailable while the server is shutting down")
            else:
                # Transfer the caller's slot; no await separates these steps.
                reservation.held = False
            record.mbox_slot_held = True
            self._jobs[job_id] = record
        work = self._run_mbox_job(job_id)
        task: asyncio.Task[None] | None = None
        try:
            task = asyncio.create_task(work)
            self._track_task(task, job_id, mbox_record=record)
        except BaseException:
            # Without a tracked task nothing would settle this record, so undo
            # the admission here; the slot flag makes the release exactly once.
            if task is None:
                work.close()
            else:
                task.cancel()
                self._tasks.discard(task)
                self._mbox_tasks.discard(task)
            if previous is None:
                self._jobs.pop(job_id, None)
            else:
                self._jobs[job_id] = previous
            self._release_mbox_slot(record)
            runner.close_unstarted()
            raise
        return JobCreateResponse(
            id=job_id, status=record.status,
            output_location=record.output_location.model_copy(deep=True),
        )

    def _track_task(
        self, task: asyncio.Task[None], job_id: str, *, mbox_record: _JobRecord | None = None,
    ) -> None:
        self._tasks.add(task)
        if mbox_record is not None:
            self._mbox_tasks.add(task)

        def _on_task_done(done_task: asyncio.Task[None]) -> None:
            self._tasks.discard(done_task)
            self._mbox_tasks.discard(done_task)
            if mbox_record is not None:
                self._settle_mbox_job(mbox_record, cancelled=done_task.cancelled())
            if done_task.cancelled():
                return
            if (exc := done_task.exception()) is not None:
                logger.error(
                    "Background job %s failed unexpectedly",
                    job_id,
                    exc_info=(type(exc), exc, exc.__traceback__),
                )

        task.add_done_callback(_on_task_done)

    def _release_mbox_slot(self, record: _JobRecord) -> None:
        if record.mbox_slot_held:
            record.mbox_slot_held = False
            self._active_mbox_jobs -= 1

    def _settle_mbox_job(self, record: _JobRecord, *, cancelled: bool) -> None:
        """Release the slot and end the job if its task exited without committing.

        A Task cancelled before its first step never runs ``_run_mbox_job``. This
        runs synchronously on the loop, and no locked section awaits while it
        changes job state; after a normal commit it finds nothing left to do.
        """
        self._release_mbox_slot(record)
        if record.status in TERMINAL_STATUSES:
            return
        runner = record.mbox_runner
        assert runner is not None
        if cancelled and record.status == "queued":
            # No worker started, so no output folder or report exists.
            runner.close_unstarted()
            record.cancel_requested = True
            self._transition(record, "cancelled")
            return
        runner.fail_unexpected()
        if record.status == "queued":
            self._transition(record, "running")
        self._transition(record, "failed")

    async def shutdown_mbox_jobs(self) -> None:
        """Stop admission, signal cancellation and wait for archive workers/reports."""
        async with self._lock:
            self._mbox_shutting_down = True
            for record in self._jobs.values():
                if record.mbox_runner is not None and record.status not in TERMINAL_STATUSES:
                    if record.mbox_runner.request_cancel():
                        record.cancel_requested = True
            tasks = list(self._mbox_tasks)
        if tasks:
            await asyncio.gather(*(asyncio.shield(task) for task in tasks), return_exceptions=True)

    async def get_job(self, job_id: str) -> JobStatusResponse | None:
        async with self._lock:
            record = self._jobs.get(job_id)
            if record is None:
                return None
            return self._to_response(record)

    async def list_terminal_jobs(self, limit: int = 50) -> tuple[list[JobStatusResponse], AggregateTotals]:
        async with self._lock:
            terminal = [
                record for record in self._jobs.values()
                if record.status in TERMINAL_STATUSES
            ]
            terminal.sort(
                key=lambda r: (r.finished_at or r.created_at, r.created_at, r.id),
                reverse=True,
            )

            total_written = 0
            total_skipped = 0
            total_errors = 0
            for record in terminal:
                total_written += record.summary.written
                total_skipped += record.summary.skipped
                total_errors += record.summary.errors

            totals = AggregateTotals(
                jobs_completed=len(terminal),
                total_written=total_written,
                total_skipped=total_skipped,
                total_errors=total_errors,
            )

            responses = [self._to_response(record) for record in terminal[:limit]]
            return responses, totals

    async def cancel_job(self, job_id: str) -> JobCancelResponse | None:
        async with self._lock:
            record = self._jobs.get(job_id)
            if record is None:
                return None

            if record.status in TERMINAL_STATUSES:
                return JobCancelResponse(id=job_id, status=record.status, accepted=False)

            if record.mbox_runner is not None:
                accepted = record.mbox_runner.request_cancel()
                if accepted:
                    record.cancel_requested = True
                return JobCancelResponse(id=job_id, status=record.status, accepted=accepted)

            record.cancel_requested = True
            if record.status == "queued":
                self._transition(record, "cancelled")

            return JobCancelResponse(id=job_id, status=record.status, accepted=True)

    async def retry_job(self, job_id: str, action: str) -> JobCreateResponse:
        async with self._lock:
            record = self._jobs.get(job_id)
            if record is None:
                raise KeyError(job_id)
            if record.status not in TERMINAL_STATUSES:
                raise RuntimeError("job is not terminal")
            if record.mbox_runner is not None:
                raise RuntimeError("MBOX jobs do not use EML retry actions; create a new archive job")
            if action not in {_RETRY_WITH_HTML_REPAIR, _RETRY_WITH_HTML_FALLBACK}:
                raise ValueError(f"unsupported retry action: {action}")
            if not any(item.get("kind") == action for item in record.recovery_actions):
                raise RuntimeError("retry action is not available for this job")

            option_updates = (
                {"allow_html_repair_on_panic": True}
                if action == _RETRY_WITH_HTML_REPAIR
                else {"allow_fallback_on_html_error": True}
            )
            request = record.request.model_copy(
                update={"options": record.request.options.model_copy(update=option_updates)}
            )
            origin = record.origin

        return await self.create_job(request, origin=origin)

    async def wait_for_terminal(self, job_id: str, *, timeout: float = 5.0) -> JobStatusResponse:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            snapshot = await self.get_job(job_id)
            if snapshot is None:
                raise KeyError(job_id)
            if snapshot.status in TERMINAL_STATUSES:
                return snapshot

            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError(job_id)

            await asyncio.sleep(0.01)

    @staticmethod
    def _resolve_files(request: JobCreateRequest, *, cabinet_root: Path) -> list[Path]:
        input_path = Path(request.input_path).expanduser().resolve()
        if path_is_within(input_path, cabinet_root):
            raise ValueError(f"Cabinet sources are not allowed: {input_path}")

        if request.mode == "file":
            if not input_path.exists() or not input_path.is_file():
                raise ValueError(f"Input file does not exist: {input_path}")
            if input_path.suffix.lower() != ".eml":
                raise ValueError(f"Input must be a .eml file: {input_path}")
            return [input_path]

        if not input_path.exists() or not input_path.is_dir():
            raise ValueError(f"Input directory does not exist: {input_path}")

        files: list[Path] = []
        seen_resolved: set[Path] = set()
        # os.walk does not follow directory symlinks, so every directory it
        # descends is a real path under input_path and a Cabinet subtree can be
        # pruned before it is read.
        for dirpath, dirnames, filenames in os.walk(input_path):
            current = Path(dirpath)
            dirnames[:] = [name for name in dirnames if not path_is_within(current / name, cabinet_root)]
            for name in filenames:
                candidate = current / name
                if candidate.suffix.lower() != ".eml" or not candidate.is_file():
                    continue
                try:
                    resolved_candidate = candidate.resolve()
                    if not resolved_candidate.is_relative_to(input_path):
                        continue
                    if path_is_within(resolved_candidate, cabinet_root):
                        continue
                    if resolved_candidate in seen_resolved:
                        continue
                except (OSError, RuntimeError):
                    continue
                if candidate.name.startswith("._") or resolved_candidate.name.startswith("._"):
                    try:
                        resolved_stat = resolved_candidate.lstat()
                    except FileNotFoundError:
                        continue
                    except OSError:
                        resolved_stat = None
                    if resolved_stat is not None:
                        if not stat.S_ISREG(resolved_stat.st_mode):
                            continue
                        if resolved_stat.st_ino != 0:
                            try:
                                if is_appledouble_sidecar(resolved_candidate):
                                    continue
                            except (
                                FileNotFoundError,
                                CandidateChangedError,
                                NotRegularFileError,
                                RuntimeError,
                            ):
                                continue
                            except OSError:
                                pass
                seen_resolved.add(resolved_candidate)
                files.append(resolved_candidate)
        return sorted(files)

    def _output_location_for_request(
        self, request: JobCreateRequest, *, cabinet_root: Path
    ) -> OutputLocation:
        input_path = Path(request.input_path).expanduser().resolve()
        bundle_path = None
        if request.mode == "file":
            bundle_path = str((cabinet_root / (input_path.stem or "message")).resolve())
        return OutputLocation(
            strategy="cabinet",
            cabinet_path=str(cabinet_root),
            bundle_path=bundle_path,
        )

    def _transition(self, record: _JobRecord, new_status: JobStatus) -> None:
        allowed = ALLOWED_TRANSITIONS.get(record.status, set())
        if new_status not in allowed:
            raise ValueError(f"Invalid status transition {record.status} -> {new_status}")

        record.status = new_status
        now = datetime.now(UTC)

        if new_status == "running" and record.started_at is None:
            record.started_at = now

        if new_status in TERMINAL_STATUSES:
            record.finished_at = now
            record.progress.current = None
            # Nothing reads the admitted file list or per-file report entries
            # after a job ends (the report is written before this transition),
            # so retained history keeps only what responses serve.
            record.files = []
            record.report_entries = []
            self._prune_terminal_jobs_locked()

    def _prune_terminal_jobs_locked(self) -> None:
        terminal_records = [record for record in self._jobs.values() if record.status in TERMINAL_STATUSES]
        if len(terminal_records) <= self._max_retained_terminal_jobs:
            return

        terminal_records.sort(
            key=lambda record: (
                record.finished_at or record.created_at,
                record.created_at,
                record.id,
            )
        )
        to_remove = len(terminal_records) - self._max_retained_terminal_jobs
        for record in terminal_records[:to_remove]:
            self._jobs.pop(record.id, None)

    def _to_response(self, record: _JobRecord) -> JobStatusResponse:
        mbox = None
        summary = record.summary.model_copy(deep=True)
        errors = [item.model_copy(deep=True) for item in record.errors]
        resumable = False
        if record.mbox_runner is not None:
            mbox, summary, errors = record.mbox_runner.snapshot()
            resumable = record.status in TERMINAL_STATUSES and record.mbox_runner.resumable
        return JobStatusResponse(
            id=record.id,
            status=record.status,
            kind="mbox" if mbox is not None else "eml",
            origin=record.origin,
            output_location=record.output_location.model_copy(deep=True),
            cancel_requested=record.cancel_requested,
            progress=record.progress.model_copy(deep=True),
            mbox=mbox,
            resumable=resumable,
            summary=summary,
            errors=errors,
            recovery_actions=[dict(item) for item in record.recovery_actions],
            diagnostics=None if record.diagnostics is None else record.diagnostics.model_copy(deep=True),
            report_path=record.report_path,
            created_at=record.created_at,
            started_at=record.started_at,
            finished_at=record.finished_at,
        )

    async def _run_mbox_job(self, job_id: str) -> None:
        record = self._jobs[job_id]
        runner = record.mbox_runner
        assert runner is not None

        def request_cancel() -> None:
            if runner.request_cancel():
                record.cancel_requested = True

        @asynccontextmanager
        async def locked():
            # A direct Task.cancel during a lock wait must not strand a queued
            # job or skip committing an already-finished worker's real outcome.
            while True:
                try:
                    await self._lock.acquire()
                    break
                except asyncio.CancelledError:
                    request_cancel()
            try:
                yield
            finally:
                self._lock.release()

        try:
            async with locked():
                self._transition(record, "running")
            # An executor Future is not an independently cancellable asyncio Task
            # during loop shutdown. Shielding it preserves the completion handle.
            worker = asyncio.get_running_loop().run_in_executor(None, copy_context().run, runner.run)
            while True:
                try:
                    # Cancelling this await must never orphan the conversion thread.
                    outcome = await asyncio.shield(worker)
                    break
                except asyncio.CancelledError:
                    request_cancel()
        except Exception as exc:
            logger.error("MBOX job %s failed unexpectedly", job_id, exc_info=(type(exc), exc, exc.__traceback__))
            runner.fail_unexpected()
            outcome = MboxJobOutcome("failed", None)
        async with locked():
            _, record.summary, _ = runner.snapshot()
            record.report_path = outcome.report_path
            if runner.descriptor_unrecorded:
                self._unrecorded_mbox_jobs.add(job_id)
            self._release_mbox_slot(record)
            self._transition(record, outcome.status)

    async def _record_run_failure(
        self,
        job_id: str,
        exc: Exception,
        *,
        transition: bool = True,
    ) -> None:
        async with self._lock:
            record = self._jobs[job_id]
            if isinstance(exc, ExceptionGroup):
                for sub_exc in exc.exceptions:
                    record.errors.append(
                        ErrorItem(
                            path=None,
                            code="job_failure",
                            message=str(sub_exc),
                            stage="backend",
                        )
                    )
                error_count = len(exc.exceptions)
                record.summary.errors += error_count
                record.progress.failed += error_count
            else:
                record.errors.append(
                    ErrorItem(path=None, code="job_failure", message=str(exc), stage="backend")
                )
                record.summary.errors += 1
                record.progress.failed += 1
            if transition and record.status == "running":
                self._transition(record, "failed")

    async def _run_job(self, job_id: str) -> None:
        async with self._lock:
            record = self._jobs.get(job_id)
            if record is None or record.status != "queued":
                return
            if record.cancel_requested:
                self._transition(record, "cancelled")
                return
            self._transition(record, "running")

        async with self._lock:
            # Workers share one iterator over the admitted list rather than a
            # queue holding a second copy of it.
            pending = iter(self._jobs[job_id].files)

        async def worker() -> None:
            while True:
                item = next(pending, None)
                if item is None:
                    return

                async with self._lock:
                    record = self._jobs[job_id]
                    if record.cancel_requested:
                        return
                    record.progress.current = str(item)
                    request = record.request

                core_options = ConvertOptions(**request.options.model_dump())
                source_handling: Literal["move", "copy", "delete"] = (
                    "delete" if request.options.delete_eml else "move"
                )

                try:
                    result, diagnostics = await asyncio.to_thread(
                        run_bundle_conversion,
                        item,
                        bundle_root=record.cabinet_root,
                        options=core_options,
                        source_handling=source_handling,
                    )
                except Exception as exc:
                    async with self._lock:
                        record = self._jobs[job_id]
                        record.progress.failed += 1
                        record.summary.errors += 1
                        record.errors.append(
                            ErrorItem(
                                path=str(item),
                                code="backend_exception",
                                message=str(exc),
                                stage="backend",
                            )
                        )
                        if record.request.options.report:
                            from dead_letter.core.report import ReportEntry
                            record.report_entries.append(ReportEntry(
                                source=report_source_for_path(
                                    item,
                                    input_path=record.request.input_path,
                                    mode=record.request.mode,
                                ),
                                output=None,
                                success=False,
                                error={"code": "backend_exception", "message": str(exc), "stage": "backend"},
                            ))
                    continue

                async with self._lock:
                    record = self._jobs[job_id]
                    if record.request.mode == "file":
                        record.diagnostics = None if diagnostics is None else QualityDiagnostics.model_validate(diagnostics)

                    if result.success:
                        record.progress.completed += 1
                        if result.dry_run:
                            record.summary.skipped += 1
                        else:
                            record.summary.written += 1
                        if record.request.mode == "file" and result.bundle is not None:
                            record.output_location.bundle_path = str(result.bundle)
                        if record.request.options.report:
                            from dead_letter.core.report import ReportEntry
                            diag_dict = diagnostics if isinstance(diagnostics, dict) else None
                            record.report_entries.append(ReportEntry(
                                source=report_source_for_path(
                                    item,
                                    input_path=record.request.input_path,
                                    mode=record.request.mode,
                                ),
                                output=(
                                    None
                                    if result.dry_run or result.bundle is None
                                    else str(result.bundle.relative_to(record.cabinet_root))
                                ),
                                success=True,
                                diagnostics=diag_dict,
                            ))
                    else:
                        record.progress.failed += 1
                        record.summary.errors += 1
                        record.errors.append(bundle_result_to_error(result))
                        if record.request.options.report:
                            from dead_letter.core.report import ReportEntry
                            record.report_entries.append(ReportEntry(
                                source=report_source_for_path(
                                    item,
                                    input_path=record.request.input_path,
                                    mode=record.request.mode,
                                ),
                                output=None,
                                success=False,
                                error={"code": result.error_code or "unknown", "message": result.error or "", "stage": "core"},
                            ))
                        if record.request.mode == "file" and result.error_code == "html_markdown_failed":
                            if (
                                result.html_repair_available is True
                                and not record.request.options.allow_html_repair_on_panic
                            ):
                                record.recovery_actions = [dict(_HTML_REPAIR_ACTION)]
                            elif (
                                result.plain_text_fallback_available is True
                                and not record.request.options.allow_fallback_on_html_error
                            ):
                                record.recovery_actions = [dict(_HTML_FALLBACK_ACTION)]
                            else:
                                record.recovery_actions = []
                        else:
                            record.recovery_actions = []
                    if record.cancel_requested:
                        return

        try:
            async with asyncio.TaskGroup() as group:
                for _ in range(self._worker_count):
                    group.create_task(worker())
        except Exception as exc:
            await self._record_run_failure(job_id, exc, transition=False)

        async with self._lock:
            record = self._jobs[job_id]
            if record.status in TERMINAL_STATUSES:
                final_status: JobStatus | None = None
            elif record.cancel_requested:
                final_status = "cancelled"
            elif record.request.mode == "file" and record.summary.errors > 0:
                final_status = "failed"
            elif record.summary.errors > 0:
                final_status = "completed_with_errors"
            else:
                final_status = "succeeded"

        # Write report if enabled. The inputs are captured under the lock; the
        # report is built and written in a worker thread without it. The job
        # stays non-terminal until the locked section below records the report
        # path and applies the terminal status together.
        report_inputs: dict[str, object] | None = None
        report_file = None
        async with self._lock:
            record = self._jobs[job_id]
            if record.request.options.report:
                started = record.started_at or record.created_at
                report_inputs = {
                    "entries": record.report_entries,
                    "options": record.request.options.model_dump(),
                    "job_status": final_status or record.status,
                    "duration_ms": int((datetime.now(UTC) - started).total_seconds() * 1000),
                    "input_path": record.request.input_path,
                    "input_mode": record.request.mode,
                    "total": record.progress.total,
                    "cabinet_root": Path(record.cabinet_root),
                }

        if report_inputs is not None:
            report_file = await asyncio.to_thread(_build_and_write_report, job_id, **report_inputs)

        async with self._lock:
            record = self._jobs.get(job_id)
            if record is not None and report_file is not None:
                record.report_path = str(report_file)
            if record is not None and final_status is not None and record.status not in TERMINAL_STATUSES:
                status_to_apply = "cancelled" if record.cancel_requested else final_status
                self._transition(record, status_to_apply)
            input_path = None if record is None else Path(record.request.input_path)
        if input_path is not None and input_path.name.startswith("_batch-") and input_path.is_dir():
            try:
                input_path.rmdir()
            except OSError:
                pass
