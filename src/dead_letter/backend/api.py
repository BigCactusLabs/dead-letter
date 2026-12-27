"""FastAPI app exposing async backend job APIs."""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import re
import secrets
import shutil
import subprocess as subprocess
import sys as sys
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager, suppress
from io import BufferedWriter
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.middleware.body_limit import RequestBodyLimitMiddleware
from starlette.middleware.trustedhost import (
    parse_host_header,  # pyright: ignore[reportPrivateImportUsage]  # Starlette omits it from __all__
)
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from dead_letter import __version__ as __version__
from dead_letter.backend import _api_routes, _upload_publish, mbox_jobs as mbox_jobs
from dead_letter.backend.filesystem import FilesystemBrowser
from dead_letter.backend.jobs import JobManager, ReservedDir, remove_stale_batch_dirs
from dead_letter.backend.schemas import ErrorItem, ErrorStage
from dead_letter.backend.settings import SettingsStore, WorkflowSettings
from dead_letter.backend._upload_publish import (
    PublishedUpload,
    UploadPublishError,
    _ANY_LINK_ERROR_FALLS_BACK,
    _LINK_UNSUPPORTED_ERRNOS,
    _RENAME_UNSUPPORTED_ERRNOS,
    copy_upload as _copy_upload,
    open_exclusive_private,
    publish_upload,
    unlink_if_unchanged,
)
from dead_letter.core.attachments import has_reserved_device_stem
from dead_letter.backend.uploads import (
    CloseUnreadBodyMiddleware,
    ensure_upload_space as ensure_upload_space,
    parse_mbox_upload_request as parse_mbox_upload_request,
    prepare_staging_dir as prepare_staging_dir,
    stage_mbox_upload_with_identity as stage_mbox_upload_with_identity,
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
_MAX_IMPORT_STEM_CHARS = 220
_IMPORT_UNSAFE_CHARS_RE = re.compile(r'[\\/:*?"<>|]+')
_IMPORT_STREAM_CHUNK_SIZE = 1024 * 1024
logger = logging.getLogger(__name__)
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
_SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"permissions-policy", b"camera=(), microphone=(), geolocation=(), usb=(), payment=()"),
    (
        b"content-security-policy",
        (
            b"default-src 'self'; script-src 'self' 'unsafe-eval'; "
            b"style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            b"font-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
            b"object-src 'none'; base-uri 'self'"
        ),
    ),
)
_SECURITY_HEADER_NAMES = frozenset(name for name, _ in _SECURITY_HEADERS)


class _SecurityHeadersMiddleware:
    """Attach defense-in-depth HTTP security headers without duplicating them."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_security_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [
                    (key, value)
                    for key, value in message.get("headers", [])
                    if key.lower() not in _SECURITY_HEADER_NAMES
                ]
                headers.extend(_SECURITY_HEADERS)
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_security_headers)


class UploadTooLargeError(RuntimeError):
    """Raised when an upload exceeds the backend file-size limit."""


class _UploadReader(Protocol):
    async def read(self, size: int = -1) -> bytes: ...


def _import_target_in_dir(target_dir: Path, filename: str, *, index: int = 1) -> Path:
    safe_name = Path(filename).name or "upload.eml"
    # Preserve leading dots (e.g., AppleDouble "._*" sidecars) while removing unsafe chars.
    stem = _IMPORT_UNSAFE_CHARS_RE.sub("_", Path(safe_name).stem).rstrip(" .") or "upload"
    if has_reserved_device_stem(stem):
        stem = f"_{stem}"
    stem = stem[:_MAX_IMPORT_STEM_CHARS]
    suffix = f"-{index}" if index > 1 else ""
    return target_dir.resolve() / f"{stem}{suffix}.eml"


def _import_target_path(settings: WorkflowSettings, filename: str, *, index: int = 1) -> Path:
    return _import_target_in_dir(settings.inbox_path, filename, index=index)


def _batch_import_target_path(batch_dir: Path, filename: str, *, index: int = 1) -> Path:
    return _import_target_in_dir(batch_dir, filename, index=index)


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
        with open_exclusive_private(part) as handle:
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
    batch_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    published = await _write_upload(
        batch_dir,
        content,
        lambda index: _batch_import_target_path(batch_dir, filename, index=index),
    )
    return published.path


@contextmanager
def _reserve_batch_import_dir(batch_dir: Path) -> Iterator[ReservedDir]:
    batch_dir.parent.mkdir(parents=True, exist_ok=True)
    batch_dir.mkdir(mode=0o700)
    try:
        # Identify the directory just created, so cleanup can tell if it is replaced.
        yield ReservedDir.capture(batch_dir, batch_dir.parent)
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
    host_headers = request.headers.getlist("host")
    if len(host_headers) != 1:
        return False
    parsed = parse_host_header(host_headers[0])
    if parsed is None:
        return False
    host = parsed.host
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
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
            if configured is not None:
                await asyncio.to_thread(remove_stale_batch_dirs, configured.inbox_path)
            yield
        finally:
            try:
                await watcher.stop()
            finally:
                if hasattr(job_manager, "shutdown_all_jobs"):
                    await job_manager.shutdown_all_jobs()
                elif hasattr(job_manager, "shutdown_mbox_jobs"):
                    await job_manager.shutdown_mbox_jobs()

    app = FastAPI(lifespan=lifespan)
    app.state.job_manager = job_manager
    app.state.fs_browser = fs_browser
    app.state.settings = settings
    app.state.watch_manager = watcher
    app.state.csrf_token = secrets.token_urlsafe(32)
    # Added first, so it runs inside the CSRF check and leaves its 403s intact.
    app.add_middleware(RequestBodyLimitMiddleware, max_body_size=_MAX_API_BODY_BYTES)

    @app.middleware("http")
    async def csrf_middleware(request: Request, call_next):
        if not _is_trusted_api_host(request):
            return _host_validation_error_response("untrusted host is not allowed")

        if request.url.path.startswith("/api/") and request.method.upper() not in _SAFE_API_METHODS:
            if request.headers.get("sec-fetch-site", "").lower() == "cross-site":
                return _csrf_error_response("cross-site requests are not allowed")

            origin = request.headers.get("origin")
            if origin is not None and origin != _request_origin(request):
                return _csrf_error_response("cross-origin requests are not allowed")

            csrf_token = request.headers.get(_CSRF_HEADER_NAME)
            if csrf_token is None or not hmac.compare_digest(csrf_token, app.state.csrf_token):
                return _csrf_error_response("missing or invalid CSRF token")

        return await call_next(request)

    # Added after CSRF so it wraps rejections too; security headers sit outermost.
    app.add_middleware(CloseUnreadBodyMiddleware)
    app.add_middleware(_SecurityHeadersMiddleware)

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(_request, exc: RequestValidationError):
        status = (
            422
            if any(
                error["type"] in {"mbox_member_requires_archive", "mbox_invalid_member"}
                for error in exc.errors()
            )
            else 400
        )
        return JSONResponse(status_code=status, content=_validation_error_payload(exc))

    ctx = _api_routes._AppContext(
        api=sys.modules[__name__],
        app=app,
        job_manager=job_manager,
        fs_browser=fs_browser,
        watcher=watcher,
    )
    _api_routes.register_system_routes(ctx)
    _api_routes.register_job_routes(ctx)
    _api_routes.register_mbox_routes(ctx)
    _api_routes.register_import_routes(ctx)
    _api_routes.register_watch_routes(ctx)

    return app
