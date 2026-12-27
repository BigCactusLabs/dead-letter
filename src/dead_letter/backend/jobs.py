"""In-memory job orchestration for backend API."""

from __future__ import annotations

import asyncio
import concurrent.futures
import functools
import logging
import os
import stat
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from contextvars import copy_context
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from dead_letter.backend.filesystem import expand_user_path, path_is_dir, path_is_file, resolve_path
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
from dead_letter.core.report import ReportEntry
from dead_letter.core._pipeline import (
    _bundle_slug,
    convert_to_bundle_with_diagnostics as core_convert_to_bundle_with_diagnostics,
)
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
    # Set only for the Inbox/_batch-* directory POST /api/import-batch reserved;
    # a caller-chosen input directory is never removed.
    reserved_dir: ReservedDir | None = None
    cancel_requested: bool = False
    cancel_event: threading.Event = field(default_factory=threading.Event)
    eml_cancellation_sealed: bool = False
    mbox_runner: MboxJobRunner | None = None
    mbox_slot_held: bool = False


_CONVERSION_SKIPPED = object()


@dataclass(frozen=True, slots=True)
class ReservedDir:
    """A directory the server created for one job, identified as it was then.

    Identity is ``(st_dev, st_ino)``; a directory removed and recreated at the
    same path can reuse the inode number, so cleanup can then remove only an
    empty directory with exactly the reserved name, which is accepted.
    """

    path: Path
    inbox_root: Path
    st_dev: int
    st_ino: int

    @classmethod
    def capture(cls, path: Path, inbox_root: Path) -> ReservedDir:
        """Record ``path`` (just created by the caller) with its lstat identity."""
        info = os.lstat(path)
        if not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError(f"reserved directory is not a directory: {path}")
        return cls(path=path, inbox_root=inbox_root, st_dev=info.st_dev, st_ino=info.st_ino)

    def still_identifies(self) -> bool:
        """True only if ``path`` is still the real directory that was reserved."""
        try:
            info = os.lstat(self.path)
        except (OSError, ValueError):
            return False
        if not stat.S_ISDIR(info.st_mode):
            return False
        if info.st_ino:
            return (info.st_dev, info.st_ino) == (self.st_dev, self.st_ino)
        # No inode numbers on this volume: settle for the reserved name and place.
        return self.path.name.startswith("_batch-") and self.path.parent == self.inbox_root


# Another running server may have just reserved an empty directory; its upload
# fills the directory long before this.
_STALE_BATCH_DIR_SECONDS = 60 * 60


def _is_batch_dir_name(name: str) -> bool:
    """True for exactly the ``_batch-<uuid4()>`` form POST /api/import-batch creates."""
    prefix, token = name[:7], name[7:]
    try:
        parsed = UUID(token)
    except ValueError:
        return False
    return prefix == "_batch-" and parsed.version == 4 and str(parsed) == token


def remove_stale_batch_dirs(inbox_root: Path) -> None:
    """Remove empty batch directories an earlier server process left in the Inbox.

    Reservations are held in memory, so a crash or restart forgets them. Only
    ``rmdir`` is used: a directory that still holds mail is never removed.
    """
    try:
        with os.scandir(inbox_root) as entries:
            candidates = [entry for entry in entries if _is_batch_dir_name(entry.name)]
    except OSError:
        return
    now = time.time()
    for entry in candidates:
        try:
            info = os.lstat(entry.path)
            if (
                stat.S_ISDIR(info.st_mode)
                and not entry.is_junction()
                and now - info.st_mtime > _STALE_BATCH_DIR_SECONDS
            ):
                os.rmdir(entry.path)
        except OSError:
            continue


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


def _resolve_job_input(input_path: str) -> Path:
    expanded = expand_user_path(input_path)
    if not expanded.is_absolute():
        raise ValueError("input_path must be an absolute path")
    return resolve_path(expanded)


def report_source_for_path(
    path: Path, *, input_path: str, mode: str, base: Path | None = None,
) -> str:
    if mode == "directory":
        try:
            resolved_base = base if base is not None else _resolve_job_input(input_path)
            return path.relative_to(resolved_base).as_posix()
        except ValueError:
            pass
    return path.name


def _build_and_write_report(
    job_id: str,
    *,
    entries: list,
    options: dict[str, Any],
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


async def _await_through_cancel[T](future: asyncio.Future[T], on_cancel: Callable[[], None]) -> T:
    """Wait for an executor future even if the awaiting Task is cancelled, repeatedly.

    A started executor thread cannot be stopped and may still move, delete or
    write files, so its result must not be dropped. An executor Future is not
    a Task, so loop shutdown cannot cancel it; shielding it keeps the handle
    while each cancellation goes to ``on_cancel``.
    """
    while True:
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError as exc:
            if future.cancelled() or (future.done() and isinstance(future.exception(), asyncio.CancelledError)):
                # The call itself ended cancelled: the executor dropped it, or it
                # raised CancelledError. Awaiting again would repeat this forever.
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    on_cancel()
                raise RuntimeError("background call ended cancelled instead of returning") from exc
            on_cancel()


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
        self._eml_executor: concurrent.futures.ThreadPoolExecutor | None = None
        self._lock = asyncio.Lock()

    def _get_eml_executor(self) -> concurrent.futures.ThreadPoolExecutor:
        if self._eml_executor is None:
            self._eml_executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=self._worker_count,
                thread_name_prefix="dead-letter-eml",
            )
        return self._eml_executor

    @property
    def cabinet_root(self) -> Path:
        return self._cabinet_root

    def update_roots(self, *, inbox_root: str | Path, cabinet_root: str | Path) -> None:
        self._inbox_root = Path(inbox_root).expanduser().resolve()
        self._cabinet_root = Path(cabinet_root).expanduser().resolve()

    async def create_job(
        self, request: JobCreateRequest, *, origin: str = "manual", reserved_dir: ReservedDir | None = None,
    ) -> JobCreateResponse:
        """Queue an EML job.

        ``reserved_dir`` is the directory the server created for this job
        (POST /api/import-batch); it is removed when empty after a real run,
        and only while it is still that same directory.
        """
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
            reserved_dir=reserved_dir,
        )

        async with self._lock:
            self._jobs[job_id] = record

        task = asyncio.create_task(self._run_job(job_id))
        self._track_task(task, job_id, eml_record=record)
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
        if resume_of is not None:
            # Read the descriptor outside self._lock so disk I/O does not stall polling.
            current_descriptor = await asyncio.to_thread(read_job_descriptor, runner.output)
            if current_descriptor != resume_of:
                raise MboxResumeUnavailableError(
                    "This archive import changed while resuming; reload and try again"
                )
        async with self._lock:
            if resume_of is not None:
                self._refuse_active_mbox_job_locked(job_id)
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
        self,
        task: asyncio.Task[None],
        job_id: str,
        *,
        mbox_record: _JobRecord | None = None,
        eml_record: _JobRecord | None = None,
    ) -> None:
        self._tasks.add(task)
        if mbox_record is not None:
            self._mbox_tasks.add(task)

        def _on_task_done(done_task: asyncio.Task[None]) -> None:
            self._tasks.discard(done_task)
            self._mbox_tasks.discard(done_task)
            cancelled = done_task.cancelled()
            exc = None if cancelled else done_task.exception()
            if mbox_record is not None:
                self._settle_mbox_job(mbox_record, cancelled=cancelled)
            if eml_record is not None:
                self._settle_eml_job(eml_record, cancelled=cancelled, exc=exc)
            if exc is not None:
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

    @staticmethod
    def _cleanup_empty_batch_dir(record: _JobRecord) -> None:
        """Remove the server-reserved batch directory once it is empty.

        Only the recorded reserved path is a candidate, never ``input_path``;
        it is left alone if it no longer identifies the reserved directory, and
        a dry run never changes the filesystem.
        """
        request = record.request
        reserved = record.reserved_dir
        if reserved is None or not isinstance(request, JobCreateRequest) or request.options.dry_run:
            return
        if not reserved.still_identifies():
            return
        try:
            reserved.path.rmdir()
        except OSError:
            pass

    def _settle_eml_job(self, record: _JobRecord, *, cancelled: bool, exc: BaseException | None) -> None:
        """End an EML job if its task exited without committing a terminal status.

        A Task cancelled before its first step never runs ``_run_job``. Any other
        such exit is unexpected and fails the job, so it is never left queued or
        running. Like ``_settle_mbox_job`` this runs synchronously on the loop;
        after a normal commit it finds nothing left to do.
        """
        if record.status in TERMINAL_STATUSES:
            return
        if cancelled and record.status == "queued":
            # No worker started, so no source was touched and no report exists.
            record.cancel_requested = True
            record.cancel_event.set()
            self._transition(record, "cancelled")
            self._cleanup_empty_batch_dir(record)
            return
        if exc is None:
            message = "job ended before reaching a final status"
        else:
            message = str(exc) or type(exc).__name__
        self._record_run_failure_locked(record, RuntimeError(message), transition=False)
        if record.status == "queued":
            self._transition(record, "running")
        self._transition(record, "failed")
        self._cleanup_empty_batch_dir(record)

    @asynccontextmanager
    async def _locked_through_cancel(self, on_cancel: Callable[[], None]) -> AsyncIterator[None]:
        """Hold the manager lock even if the caller's Task is cancelled while waiting for it.

        Each cancellation delivered during the wait goes to ``on_cancel`` and the
        wait resumes, so a critical commit cannot be skipped. The caller decides
        whether to re-raise once its commit is done.
        """
        while True:
            try:
                await self._lock.acquire()
                break
            except asyncio.CancelledError:
                on_cancel()
        try:
            yield
        finally:
            self._lock.release()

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

    async def shutdown_all_jobs(self) -> None:
        """Stop archive admission, cancel active jobs, and wait for all workers/reports."""
        async with self._lock:
            self._mbox_shutting_down = True
            for record in self._jobs.values():
                if record.status in TERMINAL_STATUSES:
                    continue
                if record.mbox_runner is not None:
                    if record.mbox_runner.request_cancel():
                        record.cancel_requested = True
                elif not record.eml_cancellation_sealed:
                    record.cancel_requested = True
                    record.cancel_event.set()
            tasks = list(self._tasks | self._mbox_tasks)
        if tasks:
            await asyncio.gather(*(asyncio.shield(task) for task in tasks), return_exceptions=True)
        executor = self._eml_executor
        self._eml_executor = None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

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

            if record.status in TERMINAL_STATUSES or record.eml_cancellation_sealed:
                return JobCancelResponse(id=job_id, status=record.status, accepted=False)

            if record.mbox_runner is not None:
                accepted = record.mbox_runner.request_cancel()
                if accepted:
                    record.cancel_requested = True
                return JobCancelResponse(id=job_id, status=record.status, accepted=accepted)

            record.cancel_requested = True
            record.cancel_event.set()
            if record.status == "queued":
                self._transition(record, "cancelled")
                self._cleanup_empty_batch_dir(record)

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
            original = cast(JobCreateRequest, record.request)
            request = original.model_copy(
                update={"options": original.options.model_copy(update=option_updates)}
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
        input_path = _resolve_job_input(request.input_path)
        if path_is_within(input_path, cabinet_root):
            raise ValueError(f"Cabinet sources are not allowed: {input_path}")

        if request.mode == "file":
            if not path_is_file(input_path):
                raise ValueError(f"Input file does not exist: {input_path}")
            if input_path.suffix.lower() != ".eml":
                raise ValueError(f"Input must be a .eml file: {input_path}")
            return [input_path]

        if not path_is_dir(input_path):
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
        input_path = _resolve_job_input(request.input_path)
        bundle_path = None
        if request.mode == "file":
            bundle_path = str((cabinet_root / _bundle_slug(input_path)).resolve())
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

        # A direct Task.cancel during a lock wait must not strand a queued
        # job or skip committing an already-finished worker's real outcome.
        def locked() -> AbstractAsyncContextManager[None]:
            return self._locked_through_cancel(request_cancel)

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
        exc: BaseException,
        *,
        transition: bool = True,
    ) -> None:
        async with self._lock:
            self._record_run_failure_locked(self._jobs[job_id], exc, transition=transition)

    def _record_run_failure_locked(
        self, record: _JobRecord, exc: BaseException, *, transition: bool = True,
    ) -> None:
        failures = exc.exceptions if isinstance(exc, BaseExceptionGroup) else (exc,)
        for failure in failures:
            record.errors.append(
                ErrorItem(path=None, code="job_failure", message=str(failure), stage="backend")
            )
        record.summary.errors += len(failures)
        record.progress.failed += len(failures)
        if transition and record.status == "running":
            self._transition(record, "failed")

    @staticmethod
    def _safe_report_source(record: _JobRecord, item: Path, *, report_base: Path | None = None) -> str:
        try:
            request = cast(JobCreateRequest, record.request)
            return report_source_for_path(
                item,
                input_path=request.input_path,
                mode=request.mode,
                base=report_base,
            )
        except Exception as exc:
            logger.warning(
                "Falling back to filename for report source %s in job %s: %s",
                item,
                record.id,
                exc,
            )
            record.errors.append(
                ErrorItem(path=None, code="job_failure", message=str(exc), stage="backend")
            )
            record.summary.errors += 1
            return item.name

    @staticmethod
    def _record_conversion_exception_locked(
        record: _JobRecord, item: Path, exc: Exception, *, report_base: Path | None = None,
    ) -> None:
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
        request = cast(JobCreateRequest, record.request)
        if request.options.report:
            record.report_entries.append(ReportEntry(
                source=JobManager._safe_report_source(record, item, report_base=report_base),
                output=None,
                success=False,
                error={"code": "backend_exception", "message": str(exc), "stage": "backend"},
            ))

    @staticmethod
    def _record_conversion_result_locked(
        record: _JobRecord,
        item: Path,
        result: BundleResult,
        diagnostics: dict[str, object] | None,
        *,
        report_base: Path | None = None,
    ) -> None:
        request = cast(JobCreateRequest, record.request)
        if request.mode == "file":
            record.diagnostics = None if diagnostics is None else QualityDiagnostics.model_validate(diagnostics)

        if result.success:
            record.progress.completed += 1
            if result.dry_run:
                record.summary.skipped += 1
            else:
                record.summary.written += 1
            if request.mode == "file" and result.bundle is not None:
                record.output_location.bundle_path = str(result.bundle)
            if request.options.report:
                diag_dict = diagnostics if isinstance(diagnostics, dict) else None
                record.report_entries.append(ReportEntry(
                    source=JobManager._safe_report_source(record, item, report_base=report_base),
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
            if request.options.report:
                record.report_entries.append(ReportEntry(
                    source=JobManager._safe_report_source(record, item, report_base=report_base),
                    output=None,
                    success=False,
                    error={"code": result.error_code or "unknown", "message": result.error or "", "stage": "core"},
                ))
            if request.mode == "file" and result.error_code == "html_markdown_failed":
                if (
                    result.html_repair_available is True
                    and not request.options.allow_html_repair_on_panic
                ):
                    record.recovery_actions = [dict(_HTML_REPAIR_ACTION)]
                elif (
                    result.plain_text_fallback_available is True
                    and not request.options.allow_fallback_on_html_error
                ):
                    record.recovery_actions = [dict(_HTML_FALLBACK_ACTION)]
                else:
                    record.recovery_actions = []
            else:
                record.recovery_actions = []

    async def _run_job(self, job_id: str) -> None:
        """Run an EML job to a terminal status, even when its Task is cancelled.

        A cancellation before the seal becomes the job's cancel request: no new
        file starts, every started conversion finishes and is recorded, and the
        job ends cancelled. A cancellation after the seal keeps the sealed status
        its report records. Either way the terminal status is committed and the
        reserved batch-directory cleanup attempted before the CancelledError is re-raised.
        """
        record = self._jobs.get(job_id)
        if record is None:
            return
        runner = asyncio.current_task()
        assert runner is not None
        loop = asyncio.get_running_loop()
        runner_cancelled = False

        def request_cancel() -> None:
            # Once sealed, the report already carries the final status (#377).
            if not record.eml_cancellation_sealed and record.status not in TERMINAL_STATUSES:
                record.cancel_requested = True
                record.cancel_event.set()

        def runner_cancel() -> None:
            nonlocal runner_cancelled
            runner_cancelled = True
            request_cancel()

        def locked() -> AbstractAsyncContextManager[None]:
            return self._locked_through_cancel(runner_cancel)

        async with locked():
            start = record.status == "queued" and not record.cancel_requested
            if start:
                self._transition(record, "running")
            elif record.status == "queued":
                self._transition(record, "cancelled")
        if not start:
            self._cleanup_empty_batch_dir(record)
            if runner_cancelled:
                raise asyncio.CancelledError
            return

        # Workers share one iterator over the admitted list rather than a
        # queue holding a second copy of it.
        pending = iter(record.files)
        abort = False
        stop_event = threading.Event()
        job_request = cast(JobCreateRequest, record.request)
        core_options = ConvertOptions(**job_request.options.model_dump())
        source_handling: Literal["move", "copy", "delete"] = (
            "delete" if job_request.options.delete_eml else "move"
        )
        report_base: Path | None = None
        if job_request.options.report and job_request.mode == "directory":
            try:
                report_base = _resolve_job_input(job_request.input_path)
            except Exception:
                report_base = None

        def run_if_active(
            item: Path,
            *,
            bundle_root: Path,
            options: ConvertOptions,
            source_handling: Literal["move", "copy", "delete"],
        ) -> object:
            # A call that waited in the executor queue until after cancellation
            # or worker abort must not start touching its source file.
            if record.cancel_event.is_set() or stop_event.is_set():
                return _CONVERSION_SKIPPED
            return run_bundle_conversion(
                item,
                bundle_root=bundle_root,
                options=options,
                source_handling=source_handling,
            )

        async def worker() -> None:
            nonlocal abort
            this_worker = asyncio.current_task()
            worker_cancelled = False

            def worker_cancel() -> None:
                nonlocal worker_cancelled
                worker_cancelled = True
                request_cancel()

            try:
                while True:
                    try:
                        async with self._lock:
                            # A cancellation counts from when it is requested, not
                            # when it is delivered, so no file starts after it.
                            if runner.cancelling() or (this_worker is not None and this_worker.cancelling()):
                                request_cancel()
                            item = None if abort or record.cancel_requested else next(pending, None)
                            if item is None:
                                return
                            record.progress.current = str(item)
                    except asyncio.CancelledError:
                        # Cancelled before taking a file, so none was started.
                        request_cancel()
                        raise

                    try:
                        conversion = loop.run_in_executor(
                            self._get_eml_executor(),
                            copy_context().run,
                            functools.partial(
                                run_if_active,
                                item,
                                bundle_root=record.cabinet_root,
                                options=core_options,
                                source_handling=source_handling,
                            ),
                        )
                        # A started conversion cannot be stopped and may move or
                        # delete its source, so its result is always recorded.
                        outcome = await _await_through_cancel(conversion, worker_cancel)
                        if outcome is _CONVERSION_SKIPPED:
                            if worker_cancelled:
                                raise asyncio.CancelledError
                            return
                        result, diagnostics = outcome  # type: ignore[misc]
                    except Exception as exc:
                        async with self._locked_through_cancel(worker_cancel):
                            self._record_conversion_exception_locked(record, item, exc, report_base=report_base)
                    except BaseException as exc:
                        if isinstance(exc, asyncio.CancelledError):
                            raise
                        # Non-Exception BaseException (e.g., GeneratorExit) from the
                        # converter stops sibling admission while keeping item identity.
                        abort = True
                        stop_event.set()
                        async with self._locked_through_cancel(worker_cancel):
                            self._record_conversion_exception_locked(
                                record, item, RuntimeError(str(exc) or type(exc).__name__), report_base=report_base,
                            )
                        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                            raise
                        return
                    else:
                        async with self._locked_through_cancel(worker_cancel):
                            self._record_conversion_result_locked(
                                record, item, result, diagnostics, report_base=report_base,
                            )
                    if worker_cancelled:
                        raise asyncio.CancelledError
            except BaseException as exc:
                if not isinstance(exc, asyncio.CancelledError):
                    # As in a TaskGroup, an unexpected failure stops the other workers,
                    # but each first finishes and records the file it already started.
                    abort = True
                    stop_event.set()
                raise

        workers: list[asyncio.Task[None]] = []
        creation_error: BaseException | None = None
        try:
            for _ in range(self._worker_count):
                workers.append(asyncio.create_task(worker()))
        except asyncio.CancelledError:
            runner_cancel()
        except BaseException as exc:
            abort = True
            stop_event.set()
            creation_error = exc
        if workers:
            while True:
                try:
                    # asyncio.wait never cancels the workers, so every started
                    # conversion is recorded before the seal or any terminal status.
                    await asyncio.wait(workers)
                    break
                except asyncio.CancelledError:
                    runner_cancel()
        if any(task.cancelled() for task in workers):
            request_cancel()
        failures: list[BaseException] = [
            exc for task in workers if not task.cancelled() and (exc := task.exception()) is not None
        ]
        if creation_error is not None:
            failures.append(creation_error)
        if failures:
            group = BaseExceptionGroup("unhandled errors in EML job workers", failures)
            logger.error(
                "EML job %s workers failed unexpectedly", job_id, exc_info=(type(group), group, group.__traceback__),
            )
            async with locked():
                self._record_run_failure_locked(record, group, transition=False)

        # Seal the cancel decision and capture report inputs in one critical
        # section. Keep the job running until its report has been published.
        report_inputs: dict[str, Any] | None = None
        async with locked():
            request = cast(JobCreateRequest, record.request)
            if record.status in TERMINAL_STATUSES:
                final_status: JobStatus | None = None
            elif record.cancel_requested:
                final_status = "cancelled"
            elif request.mode == "file" and record.summary.errors > 0:
                final_status = "failed"
            elif record.summary.errors > 0:
                final_status = "completed_with_errors"
            else:
                final_status = "succeeded"

            record.eml_cancellation_sealed = True
            if request.options.report:
                started = record.started_at or record.created_at
                report_inputs = {
                    "entries": record.report_entries,
                    "options": request.options.model_dump(),
                    "job_status": final_status or record.status,
                    "duration_ms": int((datetime.now(UTC) - started).total_seconds() * 1000),
                    "input_path": request.input_path,
                    "input_mode": request.mode,
                    "total": record.progress.total,
                    "cabinet_root": Path(record.cabinet_root),
                }

        report_file = None
        try:
            if report_inputs is not None:
                try:
                    writing = loop.run_in_executor(
                        None,
                        copy_context().run,
                        functools.partial(_build_and_write_report, job_id, **report_inputs),
                    )
                    report_file = await _await_through_cancel(writing, runner_cancel)
                except Exception as exc:
                    # The job keeps its sealed status; it just has no report, as when
                    # the writer itself gives up and returns None.
                    logger.error(
                        "Report for job %s failed unexpectedly", job_id, exc_info=(type(exc), exc, exc.__traceback__),
                    )
        finally:
            async with locked():
                if report_file is not None:
                    record.report_path = str(report_file)
                if final_status is not None and record.status not in TERMINAL_STATUSES:
                    self._transition(record, final_status)
            self._cleanup_empty_batch_dir(record)
        if runner_cancelled:
            # The terminal status is committed; now honour the Task's cancellation.
            raise asyncio.CancelledError
