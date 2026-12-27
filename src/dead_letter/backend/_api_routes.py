"""Route-group registrars extracted from ``dead_letter.backend.api.create_app``.

Handlers read monkeypatchable helpers, modules, and limits through ``ctx.api``
so tests that patch attributes directly on ``dead_letter.backend.api`` keep
working without knowing about this internal module.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.routing import Route

from dead_letter.backend._upload_publish import PublishedUpload, UploadPublishError
from dead_letter.backend.filesystem import FilesystemBrowser, expand_user_path, resolve_path
from dead_letter.backend.jobs import JobManager
from dead_letter.backend.mbox_jobs import (
    MboxArchiveTooLargeError,
    MboxBusyError,
    MboxMemberError,
    MboxResumeSourceChangedError,
    MboxResumeUnavailableError,
)
from dead_letter.backend.schemas import (
    BatchImportStartResponse,
    ErrorItem,
    ErrorStage,
    FsEntryResponse,
    FsListResponse,
    ImportStartResponse,
    JobCancelResponse,
    JobCreateRequest,
    JobCreateResponse,
    JobHistoryResponse,
    JobOptions,
    JobRetryRequest,
    JobStatusResponse,
    MboxJobCreateRequest,
    MboxResumableJobsResponse,
    OpenFolderResponse,
    SettingsLoadError,
    SettingsResponse,
    SettingsUpdateRequest,
    WatchStartRequest,
    WatchStatusResponse,
)
from dead_letter.backend.settings import WorkflowSettings, path_is_within
from dead_letter.backend.uploads import MBOX_UPLOAD_BODY_HEADROOM_BYTES, UploadRejected
from dead_letter.backend.watch import WatchManager

_IMPORT_READ_TIMEOUT_SECONDS = 60.0
logger = logging.getLogger(__name__)


class _TimeoutUploadReader:
    """Bound each upload.read() wait without changing the reader contract."""

    def __init__(self, reader: Any, timeout_seconds: float = _IMPORT_READ_TIMEOUT_SECONDS) -> None:
        self._reader = reader
        self._timeout_seconds = timeout_seconds

    async def read(self, size: int = -1) -> bytes:
        async with asyncio.timeout(self._timeout_seconds):
            return await self._reader.read(size)


def _error_response(
    status_code: int,
    *,
    code: str,
    message: str,
    path: str | None = None,
    stage: ErrorStage = "validation",
) -> JSONResponse:
    payload = ErrorItem(path=path, code=code, message=message, stage=stage).model_dump()
    return JSONResponse(status_code=status_code, content={"errors": [payload]})


class _SettingsBackedJobCreator:
    """Adapter that refreshes configured roots before creating watched jobs."""

    def __init__(self, ctx: _AppContext) -> None:
        self._ctx = ctx
        self.cabinet_root: Path | None = None

    async def create_job(
        self,
        request: JobCreateRequest,
        *,
        origin: str = "manual",
    ) -> JobCreateResponse:
        configured = self._ctx.current_settings()
        if configured is None:
            raise RuntimeError("workflow settings are not configured")
        self._ctx.sync_job_manager_roots(configured)
        return await self._ctx.app.state.job_manager.create_job(request, origin=origin)


@dataclass
class _AppContext:
    api: Any
    app: FastAPI
    job_manager: JobManager
    fs_browser: FilesystemBrowser
    watcher: WatchManager
    watch_jobs: _SettingsBackedJobCreator = field(init=False)

    def __post_init__(self) -> None:
        self.watch_jobs = _SettingsBackedJobCreator(self)

    def current_settings(self) -> WorkflowSettings | None:
        return cast(WorkflowSettings | None, self.app.state.settings.load())

    def sync_job_manager_roots(self, configured: WorkflowSettings) -> None:
        self.watch_jobs.cabinet_root = configured.cabinet_path
        if hasattr(self.app.state.job_manager, "update_roots"):
            self.app.state.job_manager.update_roots(
                inbox_root=configured.inbox_path,
                cabinet_root=configured.cabinet_path,
            )

    def resolve_watch_target(self, path: str) -> Path:
        if "\x00" in path:
            raise ValueError("watch path contains a NUL byte")
        raw_path = expand_user_path(path)
        if raw_path.is_absolute():
            return resolve_path(raw_path)
        normalized_path = self.fs_browser.normalize_relative(path)
        return self.fs_browser.resolve_relative(normalized_path)

    async def watch_status_response(self) -> WatchStatusResponse:
        status = self.watcher.status()
        latest_job_status = None
        if status.latest_job_id is not None:
            snapshot = await self.job_manager.get_job(status.latest_job_id)
            if snapshot is not None:
                latest_job_status = snapshot.status
        return WatchStatusResponse(
            active=status.active,
            path=status.path,
            files_detected=status.files_detected,
            jobs_created=status.jobs_created,
            failed_events=status.failed_events,
            last_error=status.last_error,
            latest_job_id=status.latest_job_id,
            latest_job_status=latest_job_status,
        )


def _parse_import_options(raw_options: str) -> JobOptions | JSONResponse:
    try:
        return JobOptions.model_validate_json(raw_options)
    except ValidationError as exc:
        return _error_response(
            400,
            code="invalid_request",
            message=str(exc),
            path="options",
            stage="validation",
        )


def _closing_error(
    status_code: int,
    *,
    code: str,
    message: str,
    path: str | None = None,
    stage: ErrorStage = "validation",
) -> JSONResponse:
    response = _error_response(status_code, code=code, message=message, path=path, stage=stage)
    response.headers["connection"] = "close"
    return response


def register_system_routes(ctx: _AppContext) -> None:
    """Register session, about, settings, filesystem listing, and open-folder routes."""
    app = ctx.app
    api = ctx.api
    error_responses = api.ERROR_RESPONSES

    @app.get("/api/session", status_code=200)
    async def get_session() -> dict[str, str]:
        return {"csrf_token": app.state.csrf_token}

    @app.get("/api/about", status_code=200)
    async def get_about() -> dict[str, str]:
        return {"version": api.__version__}

    @app.get(
        "/api/settings",
        response_model=SettingsResponse,
        response_model_exclude_unset=True,
        status_code=200,
    )
    async def get_settings() -> SettingsResponse:
        result = app.state.settings.load_result()
        configured = result.settings
        if configured is None:
            if result.error is None:
                return SettingsResponse(configured=False, inbox_path=None, cabinet_path=None)
            return SettingsResponse(
                configured=False,
                inbox_path=None,
                cabinet_path=None,
                load_error=SettingsLoadError(code=result.error.code, message=result.error.message),
            )
        return SettingsResponse(
            configured=True,
            inbox_path=str(configured.inbox_path),
            cabinet_path=str(configured.cabinet_path),
        )

    @app.put(
        "/api/settings",
        response_model=SettingsResponse,
        response_model_exclude_unset=True,
        status_code=200,
        responses={400: error_responses[400], 500: error_responses[500]},
    )
    async def put_settings(request: SettingsUpdateRequest) -> SettingsResponse | JSONResponse:
        try:
            configured = app.state.settings.save(
                inbox_path=request.inbox_path,
                cabinet_path=request.cabinet_path,
            )
        except ValueError as exc:
            field_name = "cabinet_path" if "Cabinet" in str(exc) else "inbox_path"
            return _error_response(
                400,
                path=field_name,
                code="invalid_request",
                message=str(exc),
                stage="validation",
            )
        except OSError as exc:
            return _error_response(
                500,
                path=None,
                code="backend_error",
                message=str(exc),
                stage="backend",
            )

        ctx.sync_job_manager_roots(configured)

        return SettingsResponse(
            configured=True,
            inbox_path=str(configured.inbox_path),
            cabinet_path=str(configured.cabinet_path),
        )

    @app.get(
        "/api/fs/list",
        response_model=FsListResponse,
        status_code=200,
        responses={
            400: error_responses[400],
            403: error_responses[403],
            404: error_responses[404],
        },
    )
    async def list_directory(path: str = "", filter: str | None = None) -> FsListResponse | JSONResponse:
        try:
            entries = await asyncio.to_thread(ctx.fs_browser.list_dir, path, filter_ext=filter)
            normalized_path = ctx.fs_browser.normalize_relative(path)
        except PermissionError as exc:
            return _error_response(403, code="invalid_request", message=str(exc), path=path)
        except FileNotFoundError as exc:
            return _error_response(404, code="invalid_request", message=str(exc), path=path)
        except ValueError as exc:
            return _error_response(400, code="invalid_request", message=str(exc), path=path)

        return FsListResponse(
            path=normalized_path,
            entries=[
                FsEntryResponse(
                    name=entry.name,
                    path=entry.path,
                    input_path=entry.input_path,
                    type=entry.type,
                    size=entry.size,
                    modified=entry.modified,
                )
                for entry in entries
            ],
        )

    @app.post(
        "/api/open-folder",
        response_model=OpenFolderResponse,
        status_code=200,
        responses={409: error_responses[409], 500: error_responses[500]},
    )
    async def open_folder() -> OpenFolderResponse | JSONResponse:
        configured = ctx.current_settings()
        if configured is None:
            return _error_response(
                409,
                code="invalid_request",
                message="workflow settings are not configured",
                path="settings",
                stage="validation",
            )
        cabinet_path = configured.cabinet_path
        cabinet_str = str(cabinet_path)
        if cabinet_str.startswith(("\\\\", "//")):
            return _error_response(
                400,
                code="invalid_request",
                message="UNC paths cannot be opened with the system file manager",
                path=cabinet_str,
                stage="validation",
            )
        if api.sys.platform == "darwin" and cabinet_path.suffix.lower() == ".app":
            return _error_response(
                400,
                code="invalid_request",
                message="application bundles cannot be opened as Cabinet folders",
                path=cabinet_str,
                stage="validation",
            )
        popen_kwargs: dict[str, Any] = {
            "stdin": api.subprocess.DEVNULL,
            "stdout": api.subprocess.DEVNULL,
            "stderr": api.subprocess.DEVNULL,
        }
        if api.os.name == "posix":
            popen_kwargs["start_new_session"] = True
        try:
            cabinet_path.mkdir(parents=True, exist_ok=True)
            if api.sys.platform == "darwin":
                command = ["open", str(cabinet_path)]
            elif api.sys.platform.startswith("win"):
                command = ["explorer", str(cabinet_path)]
            else:
                command = ["xdg-open", str(cabinet_path)]
            await asyncio.to_thread(api.subprocess.Popen, command, **popen_kwargs)
        except OSError as exc:
            return _error_response(
                500,
                code="backend_error",
                message=str(exc),
                path=str(cabinet_path),
                stage="backend",
            )
        return OpenFolderResponse(path=str(cabinet_path))


def register_job_routes(ctx: _AppContext) -> None:
    """Register job creation, retry, history, status, and cancel routes."""
    app = ctx.app
    error_responses = ctx.api.ERROR_RESPONSES

    @app.post(
        "/api/jobs",
        response_model=JobCreateResponse,
        status_code=202,
        responses={400: error_responses[400], 500: error_responses[500]},
    )
    async def create_job(request: JobCreateRequest) -> JobCreateResponse | JSONResponse:
        configured = ctx.current_settings()
        if configured is None:
            return _error_response(
                409,
                code="invalid_request",
                message="workflow settings are not configured",
                path="settings",
                stage="validation",
            )
        ctx.sync_job_manager_roots(configured)
        try:
            return await ctx.job_manager.create_job(request)
        except ValueError as exc:
            return _error_response(
                400,
                path=request.input_path,
                code="invalid_request",
                message=str(exc),
                stage="validation",
            )
        except Exception:  # pragma: no cover - defensive guard
            logger.exception("Failed to create job")
            return _error_response(
                500,
                path=None,
                code="backend_error",
                message="Could not create job",
                stage="backend",
            )

    @app.post(
        "/api/jobs/{job_id}/retry",
        response_model=JobCreateResponse,
        status_code=202,
        responses={400: error_responses[400], 404: error_responses[404], 409: error_responses[409]},
    )
    async def retry_job(job_id: str, request: JobRetryRequest) -> JobCreateResponse | JSONResponse:
        try:
            return await ctx.job_manager.retry_job(job_id, request.action)
        except KeyError:
            return _error_response(404, code="invalid_request", message="unknown job", path=job_id)
        except ValueError as exc:
            return _error_response(
                400,
                path=job_id,
                code="invalid_request",
                message=str(exc),
                stage="validation",
            )
        except RuntimeError as exc:
            return _error_response(409, code="invalid_request", message=str(exc), path=job_id)

    # Register before /api/jobs/{job_id} so "history" is never parsed as a job id.
    @app.get(
        "/api/jobs/history",
        response_model=JobHistoryResponse,
        status_code=200,
    )
    async def get_job_history(limit: int = 50) -> JobHistoryResponse:
        jobs, totals = await ctx.job_manager.list_terminal_jobs(limit=max(1, min(limit, 200)))
        return JobHistoryResponse(jobs=jobs, totals=totals)

    @app.get(
        "/api/jobs/{job_id}",
        response_model=JobStatusResponse,
        status_code=200,
        responses={404: error_responses[404]},
    )
    async def get_job(job_id: str) -> JobStatusResponse | JSONResponse:
        snapshot = await ctx.job_manager.get_job(job_id)
        if snapshot is None:
            return _error_response(404, code="invalid_request", message="unknown job", path=job_id)
        return snapshot

    @app.post(
        "/api/jobs/{job_id}/cancel",
        response_model=JobCancelResponse,
        status_code=202,
        responses={404: error_responses[404], 409: error_responses[409]},
    )
    async def cancel_job(job_id: str) -> JobCancelResponse | JSONResponse:
        outcome = await ctx.job_manager.cancel_job(job_id)
        if outcome is None:
            return _error_response(404, code="invalid_request", message="unknown job", path=job_id)
        if not outcome.accepted:
            return _error_response(
                409,
                code="invalid_request",
                message=(
                    "job is already terminal"
                    if outcome.status not in {"queued", "running"}
                    else "job cancellation has closed after report finalization"
                ),
                path=job_id,
            )
        return outcome


def register_mbox_routes(ctx: _AppContext) -> None:
    """Register MBOX job creation, resume, listing, and raw-upload routes."""
    app = ctx.app
    api = ctx.api
    error_responses = api.ERROR_RESPONSES

    @app.post(
        "/api/mbox/jobs",
        response_model=JobCreateResponse,
        status_code=202,
        responses={code: error_responses[code] for code in (400, 403, 409, 413, 500)},
    )
    async def create_mbox_job(request: MboxJobCreateRequest) -> JobCreateResponse | JSONResponse:
        configured = ctx.current_settings()
        if configured is None:
            return _error_response(
                409, code="invalid_request", message="workflow settings are not configured", path="settings",
            )
        ctx.sync_job_manager_roots(configured)
        try:
            return await ctx.job_manager.create_mbox_job(request, source_root=ctx.fs_browser.root)
        except UploadRejected as exc:
            return _error_response(exc.status_code, code=exc.code, message=exc.message, path=exc.path)
        except PermissionError as exc:
            return _error_response(403, code="invalid_request", message=str(exc), path=request.input_path)
        except MboxMemberError as exc:
            return _error_response(422, code="invalid_request", message=str(exc), path="options.member")
        except MboxArchiveTooLargeError as exc:
            return _error_response(413, code="mbox_too_large", message=str(exc), path=request.input_path)
        except MboxBusyError as exc:
            return _error_response(409, code="mbox_busy", message=str(exc), path=request.input_path)
        except ValueError as exc:
            return _error_response(400, code="invalid_request", message=str(exc), path=request.input_path)
        except Exception:  # pragma: no cover - defensive guard
            return _error_response(500, code="backend_error", message="Could not start MBOX job", stage="backend")

    @app.post(
        "/api/mbox/jobs/{job_id}/resume",
        response_model=JobCreateResponse,
        status_code=202,
        responses={code: error_responses[code] for code in (403, 404, 409, 500)},
    )
    async def resume_mbox_job(job_id: str) -> JobCreateResponse | JSONResponse:
        """Continue a stopped archive job in its original Cabinet folder."""
        configured = ctx.current_settings()
        if configured is None:
            return _error_response(
                409, code="invalid_request", message="workflow settings are not configured", path="settings",
            )
        ctx.sync_job_manager_roots(configured)
        if not api.mbox_jobs.valid_job_id(job_id):
            return _error_response(404, code="invalid_request", message="unknown job", path=job_id)
        try:
            return await ctx.job_manager.resume_mbox_job(job_id, source_root=ctx.fs_browser.root)
        except KeyError:
            return _error_response(404, code="invalid_request", message="unknown job", path=job_id)
        except UploadRejected as exc:
            return _error_response(exc.status_code, code=exc.code, message=exc.message, path=exc.path)
        except MboxResumeUnavailableError as exc:
            return _error_response(409, code="mbox_resume_unavailable", message=str(exc), path=job_id)
        except MboxResumeSourceChangedError as exc:
            return _error_response(409, code="mbox_source_changed", message=str(exc), path=job_id)
        except MboxBusyError as exc:
            return _error_response(409, code="mbox_busy", message=str(exc), path=job_id)
        except Exception:  # pragma: no cover - defensive guard
            return _error_response(500, code="backend_error", message="Could not resume MBOX job", stage="backend")

    @app.get("/api/mbox/resumable", response_model=MboxResumableJobsResponse)
    async def list_resumable_mbox_jobs() -> MboxResumableJobsResponse:
        """Stopped archive jobs whose source is unchanged, newest first."""
        configured = ctx.current_settings()
        if configured is None:
            return MboxResumableJobsResponse(jobs=[])
        ctx.sync_job_manager_roots(configured)
        return MboxResumableJobsResponse(jobs=await ctx.job_manager.list_resumable_mbox_jobs())

    async def upload_mbox(request: Request) -> JSONResponse:
        """Stage one raw MBOX or compressed archive body under the Inbox and start an archive job.

        Every check that does not need the body runs before the first byte is read.
        """
        configured = ctx.current_settings()
        if configured is None:
            return _closing_error(
                409, code="invalid_request", message="workflow settings are not configured", path="settings",
            )
        try:
            upload = api.parse_mbox_upload_request(request)
        except UploadRejected as exc:
            stage: ErrorStage = "backend" if exc.code == "backend_error" else "validation"
            return _closing_error(
                exc.status_code, code=exc.code, message=exc.message, path=exc.path, stage=stage,
            )
        ctx.sync_job_manager_roots(configured)
        try:
            staging_dir = (
                api.prepare_staging_dir(configured.inbox_path)
                if upload.suffix.lower() != ".mbox"
                else None
            )
            reservation = await ctx.job_manager.reserve_mbox_slot()
        except UploadRejected as exc:
            stage: ErrorStage = "backend" if exc.code == "backend_error" else "validation"
            return _closing_error(
                exc.status_code, code=exc.code, message=exc.message, path=exc.path, stage=stage,
            )
        except MboxBusyError as exc:
            return _closing_error(409, code="mbox_busy", message=str(exc), path=upload.filename)
        except Exception:
            return _closing_error(
                500, code="backend_error", message="Could not stage MBOX upload", stage="backend",
            )
        try:
            staging_dir = staging_dir or api.prepare_staging_dir(configured.inbox_path)
            api.ensure_upload_space(staging_dir, upload.length)
            staged = await api.stage_mbox_upload_with_identity(
                request, staging_dir=staging_dir, stem=upload.stem, length=upload.length, suffix=upload.suffix,
            )
            try:
                job = await ctx.job_manager.create_staged_mbox_job(
                    MboxJobCreateRequest(input_path=str(staged.path), options=upload.options),
                    staging_root=staging_dir,
                    reservation=reservation,
                )
            except BaseException:
                with suppress(OSError):
                    api.unlink_if_unchanged(staged)
                raise
        except UploadRejected as exc:
            stage: ErrorStage = "backend" if exc.code == "backend_error" else "validation"
            return _closing_error(
                exc.status_code, code=exc.code, message=exc.message, path=exc.path, stage=stage,
            )
        except UploadPublishError as exc:
            return _closing_error(
                500, code="backend_error", message=str(exc), path=upload.filename, stage="backend",
            )
        except MboxMemberError as exc:
            return _closing_error(422, code="invalid_request", message=str(exc), path="options.member")
        except MboxArchiveTooLargeError as exc:
            return _closing_error(413, code="mbox_too_large", message=str(exc), path=upload.filename)
        except MboxBusyError as exc:
            return _closing_error(409, code="mbox_busy", message=str(exc), path=upload.filename)
        except ValueError as exc:
            return _closing_error(400, code="invalid_request", message=str(exc), path=upload.filename)
        except Exception:
            return _closing_error(
                500, code="backend_error", message="Could not stage MBOX upload", stage="backend",
            )
        finally:
            ctx.job_manager.release_mbox_slot(reservation)
        return JSONResponse(status_code=202, content=job.model_dump(mode="json"))

    # A plain Starlette route: FastAPI routes cannot raise the body-size backstop.
    app.router.routes.append(
        Route(
            "/api/mbox/uploads",
            upload_mbox,
            methods=["POST"],
            max_body_size=api.mbox_jobs.MAX_MBOX_ARCHIVE_BYTES + MBOX_UPLOAD_BODY_HEADROOM_BYTES,
        )
    )


def register_import_routes(ctx: _AppContext) -> None:
    """Register single-file and batch .eml import routes."""
    app = ctx.app
    api = ctx.api
    error_responses = api.ERROR_RESPONSES

    @app.post(
        "/api/import",
        response_model=ImportStartResponse,
        status_code=202,
        responses={
            400: error_responses[400],
            409: error_responses[409],
            413: error_responses[413],
            500: error_responses[500],
        },
    )
    async def import_file(
        file: UploadFile = File(...),
        options: str = Form("{}"),
    ) -> ImportStartResponse | JSONResponse:
        configured = ctx.current_settings()
        if configured is None:
            return _error_response(
                409,
                code="invalid_request",
                message="workflow settings are not configured",
                path="settings",
                stage="validation",
            )
        ctx.sync_job_manager_roots(configured)
        parsed_options = _parse_import_options(options)
        if isinstance(parsed_options, JSONResponse):
            return parsed_options

        filename = file.filename or "upload.eml"
        if api._import_filename_has_controls(filename):
            return _error_response(
                400, code="invalid_request", message="upload filename contains control characters", path="file",
            )
        if not filename.lower().endswith(".eml"):
            return _error_response(
                400,
                code="invalid_request",
                message="only .eml files are accepted",
                path=filename,
            )

        def suppress_if_watched(path: Path) -> None:
            watch_status = ctx.watcher.status()
            # The watcher decides membership itself: it also recognizes the
            # upload under another spelling of its root (case, firmlinks).
            if watch_status.active and watch_status.path and hasattr(ctx.watcher, "suppress_path"):
                ctx.watcher.suppress_path(path)

        imported: PublishedUpload | None = None
        try:
            # Watch suppression is applied in the same synchronous step that
            # publishes the .eml, so Watch never sees it unsuppressed.
            imported = cast(
                PublishedUpload,
                await api._write_import_file_with_identity(
                    configured,
                    filename,
                    _TimeoutUploadReader(file),
                    on_publish=suppress_if_watched,
                    reserve_copy=getattr(ctx.watcher, "reserve_upload", None),
                ),
            )
            try:
                job = await app.state.job_manager.create_job(
                    JobCreateRequest(mode="file", input_path=str(imported.path), options=parsed_options),
                    origin="import",
                )
            except BaseException:
                # No job took the file: withdraw the suppression and roll back
                # only if the published inode is still at that path.
                rollback = imported
                imported = None
                try:
                    with suppress(OSError):
                        api.unlink_if_unchanged(rollback)
                finally:
                    if hasattr(ctx.watcher, "release_suppressed_path"):
                        ctx.watcher.release_suppressed_path(rollback.path)
                raise
        except TimeoutError:
            if imported is not None:
                with suppress(OSError):
                    api.unlink_if_unchanged(imported)
            return _error_response(
                408,
                code="import_upload_timeout",
                message="upload stalled while reading request body",
                path=filename,
                stage="validation",
            )
        except api.UploadTooLargeError as exc:
            if imported is not None:
                with suppress(OSError):
                    api.unlink_if_unchanged(imported)
            return _error_response(
                413,
                code="invalid_request",
                message=str(exc),
                path=filename,
                stage="validation",
            )
        except Exception as exc:
            if imported is not None:
                with suppress(OSError):
                    api.unlink_if_unchanged(imported)
            return _error_response(
                500,
                code="backend_error",
                message=str(exc),
                path=filename,
                stage="backend",
            )

        return ImportStartResponse(
            imported_path=str(imported.path),
            id=job.id,
            status=job.status,
            output_location=job.output_location,
        )

    @app.post(
        "/api/import-batch",
        response_model=BatchImportStartResponse,
        status_code=202,
        responses={
            400: error_responses[400],
            409: error_responses[409],
            413: error_responses[413],
            422: {"description": "Unprocessable Entity"},
            500: error_responses[500],
        },
    )
    async def import_batch(
        files: list[UploadFile] = File(...),
        options: str = Form("{}"),
    ) -> BatchImportStartResponse | JSONResponse:
        configured = ctx.current_settings()
        if configured is None:
            return _error_response(
                409,
                code="invalid_request",
                message="workflow settings are not configured",
                path="settings",
                stage="validation",
            )
        ctx.sync_job_manager_roots(configured)
        parsed_options = _parse_import_options(options)
        if isinstance(parsed_options, JSONResponse):
            return parsed_options
        if not files:
            return _error_response(
                400,
                code="invalid_request",
                message="no files provided",
                path="files",
            )
        if len(files) > api._MAX_IMPORT_BATCH_FILES:
            return _error_response(
                413,
                code="invalid_request",
                message=f"batch import accepts at most {api._MAX_IMPORT_BATCH_FILES} files",
                path="files",
            )

        if any(api._import_filename_has_controls(upload.filename or "") for upload in files):
            return _error_response(
                400, code="invalid_request", message="upload filename contains control characters", path="files",
            )
        invalid_names = [
            upload.filename or "unknown"
            for upload in files
            if not (upload.filename or "").lower().endswith(".eml")
        ]
        if invalid_names:
            return _error_response(
                422,
                code="invalid_request",
                message=f"non-.eml files are not accepted: {', '.join(invalid_names)}",
                path="files",
            )

        batch_dir = configured.inbox_path / f"_batch-{api.uuid4()}"
        imported_paths: list[str] = []
        total_import_bytes = 0
        try:
            with api._reserve_batch_import_dir(batch_dir) as reserved_dir:
                for upload in files:
                    written = await api._write_batch_import_file(
                        batch_dir,
                        upload.filename or "upload.eml",
                        _TimeoutUploadReader(upload),
                    )
                    total_import_bytes += written.stat().st_size
                    if total_import_bytes > api._MAX_IMPORT_BATCH_BYTES:
                        raise api.UploadTooLargeError(
                            f"batch upload exceeds 100 MB limit ({api._MAX_IMPORT_BATCH_BYTES} bytes)"
                        )
                    imported_paths.append(str(written))

                job = await app.state.job_manager.create_job(
                    JobCreateRequest(
                        mode="directory",
                        input_path=str(batch_dir.resolve()),
                        options=parsed_options,
                    ),
                    origin="import",
                    reserved_dir=reserved_dir,
                )
        except TimeoutError:
            return _error_response(
                408,
                code="import_upload_timeout",
                message="upload stalled while reading request body",
                path="files",
                stage="validation",
            )
        except api.UploadTooLargeError as exc:
            return _error_response(
                413,
                code="invalid_request",
                message=str(exc),
                path="files",
                stage="validation",
            )
        except Exception as exc:
            message = api._format_batch_import_error(batch_dir, exc)
            return _error_response(
                500,
                code="backend_error",
                message=message,
                path="files",
                stage="backend",
            )

        return BatchImportStartResponse(
            imported_paths=imported_paths,
            id=job.id,
            status=job.status,
            output_location=job.output_location,
        )


def register_watch_routes(ctx: _AppContext) -> None:
    """Register watch status, start, and stop routes."""
    app = ctx.app
    error_responses = ctx.api.ERROR_RESPONSES

    @app.get("/api/watch", response_model=WatchStatusResponse, status_code=200)
    async def get_watch_status() -> WatchStatusResponse:
        return await ctx.watch_status_response()

    @app.post(
        "/api/watch",
        response_model=WatchStatusResponse,
        status_code=200,
        responses={
            400: error_responses[400],
            403: error_responses[403],
            404: error_responses[404],
            409: error_responses[409],
        },
    )
    async def start_watch(request: WatchStartRequest) -> WatchStatusResponse | JSONResponse:
        configured = ctx.current_settings()
        if configured is None:
            return _error_response(
                409,
                code="invalid_request",
                message="workflow settings are not configured",
                path="settings",
                stage="validation",
            )
        watch_path = request.path or str(configured.inbox_path)
        try:
            resolved_watch_path = ctx.resolve_watch_target(watch_path)
        except PermissionError as exc:
            return _error_response(403, code="invalid_request", message=str(exc), path=watch_path)
        except ValueError as exc:
            return _error_response(400, code="invalid_request", message=str(exc), path=watch_path)
        if path_is_within(resolved_watch_path, configured.cabinet_path):
            return _error_response(
                400,
                code="invalid_request",
                message="watch target cannot be inside Cabinet",
                path=watch_path,
            )
        ctx.sync_job_manager_roots(configured)
        try:
            await ctx.watcher.start(
                watch_path,
                request.options.model_dump(),
                ctx.watch_jobs,
            )
        except PermissionError as exc:
            return _error_response(403, code="invalid_request", message=str(exc), path=watch_path)
        except FileNotFoundError as exc:
            return _error_response(404, code="invalid_request", message=str(exc), path=watch_path)
        except ValueError as exc:
            return _error_response(400, code="invalid_request", message=str(exc), path=watch_path)
        except RuntimeError as exc:
            return _error_response(409, code="invalid_request", message=str(exc), path=watch_path)

        return await ctx.watch_status_response()

    @app.delete("/api/watch", response_model=WatchStatusResponse, status_code=200)
    async def stop_watch() -> WatchStatusResponse:
        await ctx.watcher.stop()
        return await ctx.watch_status_response()
