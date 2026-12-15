"""FastAPI app exposing async backend job APIs."""

from __future__ import annotations

import asyncio
import hmac
import os
import secrets
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager, suppress
from io import BufferedWriter
from pathlib import Path
from typing import Protocol, cast
from uuid import uuid4

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.exceptions import HTTPException
from starlette.middleware.body_limit import RequestBodyLimitMiddleware
from starlette.routing import Route
from starlette.types import Message, Receive, Scope, Send

from dead_letter import __version__
from dead_letter.backend import _upload_publish, mbox_jobs
from dead_letter.backend.filesystem import FilesystemBrowser
from dead_letter.backend.jobs import JobManager
from dead_letter.backend.mbox_jobs import (
    MboxArchiveTooLargeError,
    MboxBusyError,
    MboxMemberError,
    MboxResumeSourceChangedError,
    MboxResumeUnavailableError,
)
from dead_letter.backend.settings import SettingsStore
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
    SettingsResponse,
    SettingsUpdateRequest,
    WatchStartRequest,
    WatchStatusResponse,
)
from dead_letter.backend.settings import WorkflowSettings
from dead_letter.backend._upload_publish import (
    PublishedUpload,
    UploadPublishError,
    _ANY_LINK_ERROR_FALLS_BACK,
    _LINK_UNSUPPORTED_ERRNOS,
    _RENAME_UNSUPPORTED_ERRNOS,
    copy_upload as _copy_upload,
    publish_upload,
    unlink_if_unchanged,
)
from dead_letter.backend.uploads import (
    MBOX_UPLOAD_BODY_HEADROOM_BYTES,
    CloseUnreadBodyMiddleware,
    UploadRejected,
    ensure_upload_space,
    parse_mbox_upload_request,
    prepare_staging_dir,
    stage_mbox_upload_with_identity,
)
from dead_letter.backend.watch import WatchManager
from dead_letter.core._rename import (
    NoReplaceRenameUnavailable as NoReplaceRenameUnavailable,
    rename_noreplace,
)

ERROR_RESPONSES = {
    400: {"description": "Bad request"},
    403: {"description": "Forbidden"},
    404: {"description": "Not found"},
    409: {"description": "Conflict"},
    413: {"description": "Payload too large"},
    500: {"description": "Internal server error"},
}

_MAX_IMPORT_COLLISION_INDEX = 10_000
_IMPORT_STREAM_CHUNK_SIZE = 1024 * 1024
_MAX_IMPORT_FILE_BYTES = 100 * 1024 * 1024
_MAX_IMPORT_BATCH_FILES = 100
_MAX_IMPORT_BATCH_BYTES = 100 * 1024 * 1024
# App-wide request-body backstop. The largest legitimate body is a 100 MiB import
# or batch plus multipart framing, which python-multipart bounds at a few KiB of
# headers and boundary per part (at most 100 parts). The MBOX upload route raises
# its own limit to the archive cap.
_MAX_API_BODY_BYTES = 110 * 1024 * 1024
_SAFE_API_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_CSRF_HEADER_NAME = "x-dead-letter-csrf"
_TRUSTED_API_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class UploadTooLargeError(RuntimeError):
    """Raised when an upload exceeds the backend file-size limit."""


class _UploadReader(Protocol):
    async def read(self, size: int = -1) -> bytes: ...


def _import_target_path(settings: WorkflowSettings, filename: str, *, index: int = 1) -> Path:
    safe_name = Path(filename).name or "upload.eml"
    stem = Path(safe_name).stem or "upload"
    suffix = f"-{index}" if index > 1 else ""
    return settings.inbox_path.resolve() / f"{stem}{suffix}.eml"


def _batch_import_target_path(batch_dir: Path, filename: str, *, index: int = 1) -> Path:
    safe_name = Path(filename).name or "upload.eml"
    stem = Path(safe_name).stem or "upload"
    suffix = f"-{index}" if index > 1 else ""
    return batch_dir.resolve() / f"{stem}{suffix}.eml"


def _import_filename_has_controls(filename: str) -> bool:
    # Match the MBOX upload filename check for C0 control characters and DEL.
    return any(ord(char) < 0x20 or ord(char) == 0x7F for char in filename)


def _write_chunk(handle: BufferedWriter, data: bytes) -> None:
    handle.write(data)


def _cleanup_part(part: Path, part_identity: tuple[int, int] | None) -> None:
    with suppress(OSError):
        if part_identity is not None:
            unlink_if_unchanged(PublishedUpload(part, part_identity))
        else:
            part.unlink(missing_ok=True)


async def _stream_upload_to_part(
    directory: Path, upload: _UploadReader,
) -> tuple[Path, tuple[int, int] | None]:
    """Stream an upload into a private part file created exclusively in ``directory``.

    The hidden ``.part`` name never matches Watch's ``.eml`` filter or the job
    directory scan. Chunks are written in a worker thread. The part file is
    removed on every failure after creation, including cancellation.
    """
    part = directory / f".upload-{uuid4().hex}.part"
    part_created = False
    part_identity: tuple[int, int] | None = None
    try:
        with part.open("xb") as handle:
            part_created = True
            part_identity = _upload_publish.fd_identity(handle)
            written = 0
            while True:
                chunk = await upload.read(_IMPORT_STREAM_CHUNK_SIZE)
                if not chunk:
                    break
                written += len(chunk)
                if written > _MAX_IMPORT_FILE_BYTES:
                    raise UploadTooLargeError(
                        f"uploaded file exceeds 100 MB limit ({_MAX_IMPORT_FILE_BYTES} bytes)"
                    )
                await asyncio.to_thread(_write_chunk, handle, chunk)
    except BaseException:
        if part_created:
            _cleanup_part(part, part_identity)
        raise
    return part, part_identity


async def _publish_upload(
    part: Path,
    target_for_index: Callable[[int], Path],
    on_publish: Callable[[Path], None] | None,
    reserve_copy: Callable[[Path], AbstractContextManager[None]] | None,
    on_part_consumed: Callable[[], None] | None = None,
) -> PublishedUpload:
    return await publish_upload(
        part,
        target_for_index,
        max_attempts=_MAX_IMPORT_COLLISION_INDEX,
        on_publish=on_publish,
        on_part_consumed=on_part_consumed,
        reserve_copy=reserve_copy,
        sync=False,
        any_link_error_falls_back=_ANY_LINK_ERROR_FALLS_BACK,
        link_unsupported_errnos=_LINK_UNSUPPORTED_ERRNOS,
        rename_unsupported_errnos=_RENAME_UNSUPPORTED_ERRNOS,
        link_fn=os.link,
        rename_fn=rename_noreplace,
        copy_fn=_copy_upload,
    )


async def _write_upload(
    directory: Path,
    content: _UploadReader,
    target_for_index: Callable[[int], Path],
    on_publish: Callable[[Path], None] | None = None,
    reserve_copy: Callable[[Path], AbstractContextManager[None]] | None = None,
) -> PublishedUpload:
    part, part_identity = await _stream_upload_to_part(directory, content)
    part_consumed = False

    def _mark_part_consumed() -> None:
        nonlocal part_consumed
        part_consumed = True

    try:
        published = await _publish_upload(
            part,
            target_for_index,
            on_publish,
            reserve_copy,
            on_part_consumed=_mark_part_consumed,
        )
        part_consumed = part_consumed or published.part_consumed
        return published
    finally:
        if not part_consumed:
            _cleanup_part(part, part_identity)


async def _write_import_file_with_identity(
    settings: WorkflowSettings,
    filename: str,
    content: _UploadReader,
    *,
    on_publish: Callable[[Path], None] | None = None,
    reserve_copy: Callable[[Path], AbstractContextManager[None]] | None = None,
) -> PublishedUpload:
    settings.inbox_path.mkdir(parents=True, exist_ok=True)
    return await _write_upload(
        settings.inbox_path,
        content,
        lambda index: _import_target_path(settings, filename, index=index),
        on_publish,
        reserve_copy,
    )


async def _write_import_file(
    settings: WorkflowSettings,
    filename: str,
    content: _UploadReader,
    *,
    on_publish: Callable[[Path], None] | None = None,
    reserve_copy: Callable[[Path], AbstractContextManager[None]] | None = None,
) -> Path:
    published = await _write_import_file_with_identity(
        settings,
        filename,
        content,
        on_publish=on_publish,
        reserve_copy=reserve_copy,
    )
    return published.path


async def _write_batch_import_file(batch_dir: Path, filename: str, content: _UploadReader) -> Path:
    batch_dir.mkdir(parents=True, exist_ok=True)
    published = await _write_upload(
        batch_dir,
        content,
        lambda index: _batch_import_target_path(batch_dir, filename, index=index),
    )
    return published.path


@contextmanager
def _reserve_batch_import_dir(batch_dir: Path) -> Iterator[None]:
    batch_dir.parent.mkdir(parents=True, exist_ok=True)
    batch_dir.mkdir(mode=0o700)
    try:
        yield
    except BaseException:
        shutil.rmtree(batch_dir, ignore_errors=True)
        raise


def _format_batch_import_error(batch_dir: Path, exc: Exception) -> str:
    if not isinstance(exc, UploadPublishError):
        return str(exc)
    try:
        batch_dir_exists = batch_dir.exists()
    except OSError:
        batch_dir_exists = True
    cause = exc.__cause__
    if cause is not None:
        detail = str(cause)
    elif exc.state == "replaced":
        detail = "upload destination was replaced during copy"
    else:
        detail = exc.strerror or str(exc)
    if not batch_dir_exists:
        return f"Batch upload copy failed and temporary staging directory was removed: {detail}"
    retained_exists = False
    if exc.retained_path is not None:
        try:
            retained_exists = exc.retained_path.exists(follow_symlinks=False)
        except OSError:
            retained_exists = True
    if exc.retained_path is not None and retained_exists:
        return (
            f"Batch upload copy failed; temporary staging directory {batch_dir} could not be removed "
            f"and partial file remains at {exc.retained_path}: {detail}"
        )
    if exc.retained_path is not None:
        return (
            f"Batch upload copy failed; partial file was removed, but temporary staging directory "
            f"{batch_dir} could not be removed: {detail}"
        )
    return (
        f"Batch upload copy failed; temporary staging directory {batch_dir} could not be removed: "
        f"{detail}"
    )


def _validation_error_payload(exc: RequestValidationError) -> dict[str, object]:
    errors = [
        ErrorItem(
            path=".".join(str(part) for part in err.get("loc", [])[1:]) or None,
            code="validation_error",
            message=str(err.get("msg", "invalid request")),
            stage="validation",
        ).model_dump()
        for err in exc.errors()
    ]
    return {"errors": errors}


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


def _is_eml_import(scope: Scope) -> bool:
    return scope["type"] == "http" and scope["method"] == "POST" and scope["path"] in {
        "/api/import", "/api/import-batch",
    }


class _ImportAwareBodyLimitMiddleware(RequestBodyLimitMiddleware):
    """Keep the body backstop's response in the EML import error envelope."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not _is_eml_import(scope):
            await super().__call__(scope, receive, send)
            return

        replaced = False

        async def send_import_response(message: Message) -> None:
            nonlocal replaced
            if message["type"] == "http.response.start" and message["status"] == 413:
                headers = dict(message.get("headers", []))
                if headers.get(b"content-type", b"").startswith(b"text/plain"):
                    replaced = True
                    response = _error_response(413, code="invalid_request", message="Content Too Large")
                    await response(scope, receive, send)
            if not replaced:
                await send(message)

        await super().__call__(scope, receive, send_import_response)


def _csrf_error_response(message: str) -> JSONResponse:
    return _error_response(
        403,
        code="csrf_validation_failed",
        message=message,
        stage="validation",
    )


def _host_validation_error_response(message: str) -> JSONResponse:
    return _error_response(
        403,
        code="host_validation_failed",
        message=message,
        stage="validation",
    )


def _is_trusted_api_host(request: Request) -> bool:
    host = request.url.hostname
    if host is None:
        return False
    return host.rstrip(".").lower() in _TRUSTED_API_HOSTS


def _request_origin(request: Request) -> str:
    host = request.headers.get("host") or request.url.netloc
    return f"{request.url.scheme}://{host}"


def create_app(
    *,
    worker_count: int = 8,
    manager: JobManager | None = None,
    browser: FilesystemBrowser | None = None,
    settings_path: str | Path | None = None,
    watch_manager: WatchManager | None = None,
) -> FastAPI:
    fs_browser = browser or FilesystemBrowser()
    settings = SettingsStore(settings_path)
    configured = settings.load()
    job_manager = manager or JobManager(
        worker_count=worker_count,
        inbox_root=configured.inbox_path if configured is not None else None,
        cabinet_root=configured.cabinet_path if configured is not None else None,
    )
    if configured is not None and hasattr(job_manager, "update_roots"):
        job_manager.update_roots(
            inbox_root=configured.inbox_path,
            cabinet_root=configured.cabinet_path,
        )
    watcher = watch_manager or WatchManager(browser=fs_browser)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            try:
                await watcher.stop()
            finally:
                if hasattr(job_manager, "shutdown_mbox_jobs"):
                    await job_manager.shutdown_mbox_jobs()

    app = FastAPI(lifespan=lifespan)
    app.state.job_manager = job_manager
    app.state.fs_browser = fs_browser
    app.state.settings = settings
    app.state.watch_manager = watcher
    app.state.csrf_token = secrets.token_urlsafe(32)
    # Added first, so it runs inside the CSRF check and leaves its 403s intact.
    app.add_middleware(_ImportAwareBodyLimitMiddleware, max_body_size=_MAX_API_BODY_BYTES)

    @app.middleware("http")
    async def csrf_middleware(request: Request, call_next):
        if request.url.path.startswith("/api/"):
            if not _is_trusted_api_host(request):
                return _host_validation_error_response("untrusted host is not allowed")

            if request.method.upper() not in _SAFE_API_METHODS:
                if request.headers.get("sec-fetch-site", "").lower() == "cross-site":
                    return _csrf_error_response("cross-site requests are not allowed")

                origin = request.headers.get("origin")
                if origin is not None and origin != _request_origin(request):
                    return _csrf_error_response("cross-origin requests are not allowed")

                csrf_token = request.headers.get(_CSRF_HEADER_NAME)
                if csrf_token is None or not hmac.compare_digest(csrf_token, app.state.csrf_token):
                    return _csrf_error_response("missing or invalid CSRF token")

        return await call_next(request)

    # Added last, so it is outermost and also sees the CSRF and backstop rejections.
    app.add_middleware(CloseUnreadBodyMiddleware)

    def _current_settings() -> WorkflowSettings | None:
        return cast(WorkflowSettings | None, app.state.settings.load())

    def _sync_job_manager_roots(configured: WorkflowSettings) -> None:
        if hasattr(app.state.job_manager, "update_roots"):
            app.state.job_manager.update_roots(
                inbox_root=configured.inbox_path,
                cabinet_root=configured.cabinet_path,
            )

    class _SettingsBackedJobCreator:
        async def create_job(
            self,
            request: JobCreateRequest,
            *,
            origin: str = "manual",
        ) -> JobCreateResponse:
            configured = _current_settings()
            if configured is None:
                raise RuntimeError("workflow settings are not configured")
            _sync_job_manager_roots(configured)
            return await app.state.job_manager.create_job(request, origin=origin)

    def _resolve_watch_target(path: str) -> Path:
        raw_path = Path(path).expanduser()
        if raw_path.is_absolute():
            return raw_path.resolve()
        normalized_path = fs_browser.normalize_relative(path)
        return fs_browser.resolve_relative(normalized_path)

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

    def _import_settings() -> WorkflowSettings | JSONResponse:
        try:
            configured = _current_settings()
            if configured is not None:
                _sync_job_manager_roots(configured)
                return configured
        except Exception as exc:
            return _error_response(500, code="backend_error", message=str(exc), path="settings", stage="backend")
        return _error_response(
            409,
            code="invalid_request",
            message="workflow settings are not configured",
            path="settings",
        )

    async def _watch_status_response() -> WatchStatusResponse:
        status = watcher.status()
        latest_job_status = None
        if status.latest_job_id is not None:
            snapshot = await job_manager.get_job(status.latest_job_id)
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

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(_request, exc: RequestValidationError):
        status = 422 if any(error["type"] in {"mbox_member_requires_archive", "mbox_invalid_member"} for error in exc.errors()) else 400
        return JSONResponse(status_code=status, content=_validation_error_payload(exc))

    @app.exception_handler(HTTPException)
    async def import_http_exception_handler(request: Request, exc: HTTPException):
        if not _is_eml_import(request.scope):
            return await http_exception_handler(request, exc)
        response = _error_response(exc.status_code, code="invalid_request", message=str(exc.detail))
        if exc.headers:
            response.headers.update(exc.headers)
        return response

    @app.get("/api/session", status_code=200)
    async def get_session() -> dict[str, str]:
        return {"csrf_token": app.state.csrf_token}

    @app.get("/api/about", status_code=200)
    async def get_about() -> dict[str, str]:
        return {"version": __version__}

    @app.post(
        "/api/jobs",
        response_model=JobCreateResponse,
        status_code=202,
        responses={400: ERROR_RESPONSES[400], 500: ERROR_RESPONSES[500]},
    )
    async def create_job(request: JobCreateRequest) -> JobCreateResponse | JSONResponse:
        configured = _current_settings()
        if configured is None:
            return _error_response(
                409,
                code="invalid_request",
                message="workflow settings are not configured",
                path="settings",
                stage="validation",
            )
        _sync_job_manager_roots(configured)
        try:
            return await job_manager.create_job(request)
        except ValueError as exc:
            return _error_response(
                400,
                path=request.input_path,
                code="invalid_request",
                message=str(exc),
                stage="validation",
            )
        except Exception as exc:  # pragma: no cover - defensive guard
            return _error_response(
                500,
                path=None,
                code="backend_error",
                message=str(exc),
                stage="backend",
            )

    @app.post(
        "/api/mbox/jobs",
        response_model=JobCreateResponse,
        status_code=202,
        responses={code: ERROR_RESPONSES[code] for code in (400, 403, 409, 413, 500)},
    )
    async def create_mbox_job(request: MboxJobCreateRequest) -> JobCreateResponse | JSONResponse:
        configured = _current_settings()
        if configured is None:
            return _error_response(
                409, code="invalid_request", message="workflow settings are not configured", path="settings",
            )
        _sync_job_manager_roots(configured)
        try:
            return await job_manager.create_mbox_job(request, source_root=fs_browser.root)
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
        responses={code: ERROR_RESPONSES[code] for code in (403, 404, 409, 500)},
    )
    async def resume_mbox_job(job_id: str) -> JobCreateResponse | JSONResponse:
        """Continue a stopped archive job in its original Cabinet folder."""
        configured = _current_settings()
        if configured is None:
            return _error_response(
                409, code="invalid_request", message="workflow settings are not configured", path="settings",
            )
        _sync_job_manager_roots(configured)
        if not mbox_jobs.valid_job_id(job_id):
            return _error_response(404, code="invalid_request", message="unknown job", path=job_id)
        try:
            return await job_manager.resume_mbox_job(job_id, source_root=fs_browser.root)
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
        configured = _current_settings()
        if configured is None:
            return MboxResumableJobsResponse(jobs=[])
        _sync_job_manager_roots(configured)
        return MboxResumableJobsResponse(jobs=await job_manager.list_resumable_mbox_jobs())

    def _closing_error(
        status_code: int, *, code: str, message: str, path: str | None = None, stage: ErrorStage = "validation",
    ) -> JSONResponse:
        response = _error_response(status_code, code=code, message=message, path=path, stage=stage)
        response.headers["connection"] = "close"
        return response

    async def upload_mbox(request: Request) -> JSONResponse:
        """Stage one raw MBOX or compressed archive body under the Inbox and start an archive job.

        Every check that does not need the body runs before the first byte is read.
        """
        configured = _current_settings()
        if configured is None:
            return _closing_error(
                409, code="invalid_request", message="workflow settings are not configured", path="settings",
            )
        try:
            upload = parse_mbox_upload_request(request)
        except UploadRejected as exc:
            stage: ErrorStage = "backend" if exc.code == "backend_error" else "validation"
            return _closing_error(
                exc.status_code, code=exc.code, message=exc.message, path=exc.path, stage=stage,
            )
        _sync_job_manager_roots(configured)
        try:
            staging_dir = prepare_staging_dir(configured.inbox_path) if upload.suffix.lower() != ".mbox" else None
            reservation = await job_manager.reserve_mbox_slot()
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
            staging_dir = staging_dir or prepare_staging_dir(configured.inbox_path)
            ensure_upload_space(staging_dir, upload.length)
            staged = await stage_mbox_upload_with_identity(
                request, staging_dir=staging_dir, stem=upload.stem, length=upload.length, suffix=upload.suffix,
            )
            try:
                job = await job_manager.create_staged_mbox_job(
                    MboxJobCreateRequest(input_path=str(staged.path), options=upload.options),
                    staging_root=staging_dir,
                    reservation=reservation,
                )
            except BaseException:
                with suppress(OSError):
                    unlink_if_unchanged(staged)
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
            job_manager.release_mbox_slot(reservation)
        return JSONResponse(status_code=202, content=job.model_dump(mode="json"))

    # A plain Starlette route: FastAPI routes cannot raise the body-size backstop.
    app.router.routes.append(
        Route(
            "/api/mbox/uploads",
            upload_mbox,
            methods=["POST"],
            max_body_size=mbox_jobs.MAX_MBOX_ARCHIVE_BYTES + MBOX_UPLOAD_BODY_HEADROOM_BYTES,
        )
    )

    @app.post(
        "/api/jobs/{job_id}/retry",
        response_model=JobCreateResponse,
        status_code=202,
        responses={400: ERROR_RESPONSES[400], 404: ERROR_RESPONSES[404], 409: ERROR_RESPONSES[409]},
    )
    async def retry_job(job_id: str, request: JobRetryRequest) -> JobCreateResponse | JSONResponse:
        try:
            return await job_manager.retry_job(job_id, request.action)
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

    @app.get("/api/settings", response_model=SettingsResponse, status_code=200)
    async def get_settings() -> SettingsResponse:
        configured = app.state.settings.load()
        if configured is None:
            return SettingsResponse(configured=False, inbox_path=None, cabinet_path=None)
        return SettingsResponse(
            configured=True,
            inbox_path=str(configured.inbox_path),
            cabinet_path=str(configured.cabinet_path),
        )

    @app.put(
        "/api/settings",
        response_model=SettingsResponse,
        status_code=200,
        responses={400: ERROR_RESPONSES[400], 500: ERROR_RESPONSES[500]},
    )
    async def put_settings(request: SettingsUpdateRequest) -> SettingsResponse | JSONResponse:
        try:
            configured = app.state.settings.save(
                inbox_path=request.inbox_path,
                cabinet_path=request.cabinet_path,
            )
        except ValueError as exc:
            field = "cabinet_path" if "Cabinet" in str(exc) else "inbox_path"
            return _error_response(
                400,
                path=field,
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

        _sync_job_manager_roots(configured)

        return SettingsResponse(
            configured=True,
            inbox_path=str(configured.inbox_path),
            cabinet_path=str(configured.cabinet_path),
        )

    @app.get(
        "/api/jobs/history",
        response_model=JobHistoryResponse,
        status_code=200,
    )
    async def get_job_history(limit: int = 50) -> JobHistoryResponse:
        jobs, totals = await job_manager.list_terminal_jobs(limit=max(1, min(limit, 200)))
        return JobHistoryResponse(jobs=jobs, totals=totals)

    @app.get(
        "/api/jobs/{job_id}",
        response_model=JobStatusResponse,
        status_code=200,
        responses={404: ERROR_RESPONSES[404]},
    )
    async def get_job(job_id: str) -> JobStatusResponse | JSONResponse:
        snapshot = await job_manager.get_job(job_id)
        if snapshot is None:
            return _error_response(404, code="invalid_request", message="unknown job", path=job_id)
        return snapshot

    @app.post(
        "/api/jobs/{job_id}/cancel",
        response_model=JobCancelResponse,
        status_code=202,
        responses={404: ERROR_RESPONSES[404], 409: ERROR_RESPONSES[409]},
    )
    async def cancel_job(job_id: str) -> JobCancelResponse | JSONResponse:
        outcome = await job_manager.cancel_job(job_id)
        if outcome is None:
            return _error_response(404, code="invalid_request", message="unknown job", path=job_id)
        if not outcome.accepted:
            return _error_response(
                409,
                code="invalid_request",
                message=(
                    "job is already terminal" if outcome.status not in {"queued", "running"}
                    else "job cancellation has closed after report finalization"
                ),
                path=job_id,
            )
        return outcome

    @app.get(
        "/api/fs/list",
        response_model=FsListResponse,
        status_code=200,
        responses={
            400: ERROR_RESPONSES[400],
            403: ERROR_RESPONSES[403],
            404: ERROR_RESPONSES[404],
        },
    )
    async def list_directory(path: str = "", filter: str | None = None) -> FsListResponse | JSONResponse:
        try:
            entries = await asyncio.to_thread(fs_browser.list_dir, path, filter_ext=filter)
            normalized_path = fs_browser.normalize_relative(path)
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
        "/api/import",
        response_model=ImportStartResponse,
        status_code=202,
        responses={
            400: ERROR_RESPONSES[400],
            409: ERROR_RESPONSES[409],
            413: ERROR_RESPONSES[413],
            500: ERROR_RESPONSES[500],
        },
    )
    async def import_file(
        file: UploadFile = File(...),
        options: str = Form("{}"),
    ) -> ImportStartResponse | JSONResponse:
        configured = _import_settings()
        if isinstance(configured, JSONResponse):
            return configured
        parsed_options = _parse_import_options(options)
        if isinstance(parsed_options, JSONResponse):
            return parsed_options

        filename = file.filename or "upload.eml"
        if _import_filename_has_controls(filename):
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
            watch_status = watcher.status()
            if watch_status.active and watch_status.path:
                watch_path = Path(watch_status.path).expanduser().resolve()
                if path.is_relative_to(watch_path) and hasattr(watcher, "suppress_path"):
                    watcher.suppress_path(path)

        imported: PublishedUpload | None = None
        try:
            # Watch suppression is applied in the same synchronous step that
            # publishes the .eml, so Watch never sees it unsuppressed.
            imported = await _write_import_file_with_identity(
                configured, filename, file, on_publish=suppress_if_watched,
                reserve_copy=getattr(watcher, "reserve_upload", None),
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
                        unlink_if_unchanged(rollback)
                finally:
                    if hasattr(watcher, "release_suppressed_path"):
                        watcher.release_suppressed_path(rollback.path)
                raise
        except UploadTooLargeError as exc:
            if imported is not None:
                with suppress(OSError):
                    unlink_if_unchanged(imported)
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
                    unlink_if_unchanged(imported)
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
            400: ERROR_RESPONSES[400],
            409: ERROR_RESPONSES[409],
            413: ERROR_RESPONSES[413],
            422: {"description": "Unprocessable Entity"},
            500: ERROR_RESPONSES[500],
        },
    )
    async def import_batch(
        files: list[UploadFile] = File(...),
        options: str = Form("{}"),
    ) -> BatchImportStartResponse | JSONResponse:
        configured = _import_settings()
        if isinstance(configured, JSONResponse):
            return configured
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
        if len(files) > _MAX_IMPORT_BATCH_FILES:
            return _error_response(
                413,
                code="invalid_request",
                message=f"batch import accepts at most {_MAX_IMPORT_BATCH_FILES} files",
                path="files",
            )

        if any(_import_filename_has_controls(upload.filename or "") for upload in files):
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

        batch_dir = configured.inbox_path / f"_batch-{uuid4()}"
        imported_paths: list[str] = []
        total_import_bytes = 0
        try:
            with _reserve_batch_import_dir(batch_dir):
                for upload in files:
                    written = await _write_batch_import_file(
                        batch_dir,
                        upload.filename or "upload.eml",
                        upload,
                    )
                    total_import_bytes += written.stat().st_size
                    if total_import_bytes > _MAX_IMPORT_BATCH_BYTES:
                        raise UploadTooLargeError(
                            f"batch upload exceeds 100 MB limit ({_MAX_IMPORT_BATCH_BYTES} bytes)"
                        )
                    imported_paths.append(str(written))

                job = await app.state.job_manager.create_job(
                    JobCreateRequest(
                        mode="directory",
                        input_path=str(batch_dir.resolve()),
                        options=parsed_options,
                    ),
                    origin="import",
                )
        except UploadTooLargeError as exc:
            return _error_response(
                413,
                code="invalid_request",
                message=str(exc),
                path="files",
                stage="validation",
            )
        except Exception as exc:
            message = _format_batch_import_error(batch_dir, exc)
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

    @app.get("/api/watch", response_model=WatchStatusResponse, status_code=200)
    async def get_watch_status() -> WatchStatusResponse:
        return await _watch_status_response()

    @app.post(
        "/api/watch",
        response_model=WatchStatusResponse,
        status_code=200,
        responses={
            400: ERROR_RESPONSES[400],
            403: ERROR_RESPONSES[403],
            404: ERROR_RESPONSES[404],
            409: ERROR_RESPONSES[409],
        },
    )
    async def start_watch(request: WatchStartRequest) -> WatchStatusResponse | JSONResponse:
        configured = _current_settings()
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
            resolved_watch_path = _resolve_watch_target(watch_path)
        except PermissionError as exc:
            return _error_response(403, code="invalid_request", message=str(exc), path=watch_path)
        if resolved_watch_path.is_relative_to(configured.cabinet_path):
            return _error_response(
                400,
                code="invalid_request",
                message="watch target cannot be inside Cabinet",
                path=watch_path,
            )
        try:
            await watcher.start(
                watch_path,
                request.options.model_dump(),
                _SettingsBackedJobCreator(),
            )
        except PermissionError as exc:
            return _error_response(403, code="invalid_request", message=str(exc), path=watch_path)
        except FileNotFoundError as exc:
            return _error_response(404, code="invalid_request", message=str(exc), path=watch_path)
        except ValueError as exc:
            return _error_response(400, code="invalid_request", message=str(exc), path=watch_path)
        except RuntimeError as exc:
            return _error_response(409, code="invalid_request", message=str(exc), path=watch_path)

        return await _watch_status_response()

    @app.delete("/api/watch", response_model=WatchStatusResponse, status_code=200)
    async def stop_watch() -> WatchStatusResponse:
        await watcher.stop()
        return await _watch_status_response()

    @app.post(
        "/api/open-folder",
        response_model=OpenFolderResponse,
        status_code=200,
        responses={409: ERROR_RESPONSES[409], 500: ERROR_RESPONSES[500]},
    )
    async def open_folder() -> OpenFolderResponse | JSONResponse:
        configured = _current_settings()
        if configured is None:
            return _error_response(
                409,
                code="invalid_request",
                message="workflow settings are not configured",
                path="settings",
                stage="validation",
            )
        cabinet_path = configured.cabinet_path
        try:
            cabinet_path.mkdir(parents=True, exist_ok=True)
            if sys.platform == "darwin":
                subprocess.Popen(["open", str(cabinet_path)])
            elif sys.platform.startswith("win"):
                subprocess.Popen(["explorer", str(cabinet_path)])
            else:
                subprocess.Popen(["xdg-open", str(cabinet_path)])
        except OSError as exc:
            return _error_response(
                500,
                code="backend_error",
                message=str(exc),
                path=str(cabinet_path),
                stage="backend",
            )
        return OpenFolderResponse(path=str(cabinet_path))

    return app
