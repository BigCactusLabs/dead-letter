"""Collision-safe publication for staged upload files."""

from __future__ import annotations

import asyncio
import errno
import os
import shutil
import stat
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext, suppress
from dataclasses import dataclass
from io import BufferedWriter
from pathlib import Path
from typing import Literal
from uuid import uuid4

from dead_letter.core._rename import NoReplaceRenameUnavailable, rename_noreplace

_MAX_COLLISION_INDEX = 10_000
_COPY_CHUNK_SIZE = 1024 * 1024
_DEFAULT_COPYFILEOBJ = shutil.copyfileobj
_NO_SPACE_ERRNOS = frozenset(
    code for code in (getattr(errno, "ENOSPC", None), getattr(errno, "EDQUOT", None)) if code is not None
)

_LINK_UNSUPPORTED_ERRNOS = frozenset(
    code
    for name in ("EPERM", "ENOTSUP", "EOPNOTSUPP", "ENOSYS", "EMLINK", "EXDEV", "EACCES")
    if (code := getattr(errno, name, None)) is not None
)
# On Windows, CPython reports a failed os.link as EINVAL or EACCES whatever the
# cause, so only FileExistsError and storage-exhaustion errors are conclusive
# there; any other link error moves on to the next step, neither of which
# replaces an existing file.
_ANY_LINK_ERROR_FALLS_BACK = os.name == "nt"
# rename_noreplace errnos meaning the filesystem rejects the no-replace flag:
# EINVAL on Linux, ENOTSUP on macOS FAT and exFAT, ENOSYS without renameat2.
_RENAME_UNSUPPORTED_ERRNOS = frozenset(
    code
    for name in ("EINVAL", "ENOTSUP", "EOPNOTSUPP", "ENOSYS")
    if (code := getattr(errno, name, None)) is not None
)


@dataclass(frozen=True, slots=True)
class PublishedUpload:
    """Published upload destination path and its nonzero-inode identity."""

    path: Path
    identity: tuple[int, int] | None
    part_consumed: bool = False


class UploadPublishError(OSError):
    """Upload publication failed after opening the destination; a file may remain."""

    def __init__(
        self,
        errno_value: int,
        message: str,
        *,
        retained_path: Path | None = None,
        state: str = "retained",
    ) -> None:
        super().__init__(errno_value, message)
        self.retained_path = retained_path
        self.state = state


def stat_identity(path: Path) -> tuple[int, int] | None:
    """Return ``(st_dev, st_ino)`` for a regular file with a nonzero inode."""
    try:
        st = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_ino == 0:
        return None
    return (st.st_dev, st.st_ino)


def fd_identity(target: object) -> tuple[int, int] | None:
    """Return ``(st_dev, st_ino)`` from an open regular file handle when available."""
    fileno_fn = getattr(target, "fileno", None)
    if not callable(fileno_fn):
        return None
    try:
        fd = fileno_fn()
        if isinstance(fd, bool) or not isinstance(fd, int):
            return None
        st = os.fstat(fd)
    except (OSError, ValueError, TypeError):
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_ino == 0:
        return None
    return (st.st_dev, st.st_ino)


def unlink_if_unchanged(published: PublishedUpload) -> bool:
    """Unlink ``published.path`` only if it still refers to the same regular inode."""
    if published.identity is None:
        return False
    try:
        st = published.path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) != published.identity:
        return False
    try:
        os.unlink(published.path)
    except FileNotFoundError:
        return False
    return True


def copy_upload(
    part: Path,
    target: BufferedWriter,
    *,
    sync: bool = False,
    check_space: Callable[[int], None] | None = None,
    space_recheck_bytes: int = 256 * 1024 * 1024,
    total_bytes: int | None = None,
) -> None:
    """Copy ``part`` into ``target``, closing ``target`` in the worker thread."""
    if check_space is not None and space_recheck_bytes < 1:
        raise ValueError("space_recheck_bytes must be at least 1")
    # The worker owns the destination, including its final flush, sync and close.
    with target, part.open("rb") as source:
        if check_space is not None and shutil.copyfileobj is _DEFAULT_COPYFILEOBJ:
            total = os.fstat(source.fileno()).st_size if total_bytes is None else total_bytes
            copied = 0
            next_check = space_recheck_bytes
            read_size = min(_COPY_CHUNK_SIZE, space_recheck_bytes)
            while chunk := source.read(read_size):
                target.write(chunk)
                copied += len(chunk)
                if copied >= next_check:
                    while copied >= next_check:
                        next_check += space_recheck_bytes
                    check_space(max(0, total - copied))
        else:
            shutil.copyfileobj(source, target, _COPY_CHUNK_SIZE)
        if sync:
            target.flush()
            os.fsync(target.fileno())


_DEFAULT_COPY_UPLOAD = copy_upload


def _private_file_opener(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


def open_exclusive_private(path: Path) -> BufferedWriter:
    """Exclusively create a binary file with owner-only permissions on POSIX."""
    if os.name == "posix":
        return open(path, "xb", opener=_private_file_opener)
    return path.open("xb")


def _claim_upload(
    part: Path,
    candidate: Path,
    *,
    any_link_error_falls_back: bool | None = None,
    link_unsupported_errnos: frozenset[int] | None = None,
    rename_unsupported_errnos: frozenset[int] | None = None,
    link_fn: Callable[[Path, Path], None] | None = None,
    rename_fn: Callable[[Path, Path], None] | None = None,
) -> tuple[BufferedWriter | None, bool]:
    """Publish the complete file, or return an exclusively created copy destination."""
    do_link = os.link if link_fn is None else link_fn
    do_rename = rename_noreplace if rename_fn is None else rename_fn
    any_falls_back = (
        _ANY_LINK_ERROR_FALLS_BACK
        if any_link_error_falls_back is None
        else any_link_error_falls_back
    )
    unsupported_link = (
        _LINK_UNSUPPORTED_ERRNOS
        if link_unsupported_errnos is None
        else link_unsupported_errnos
    )
    unsupported_rename = (
        _RENAME_UNSUPPORTED_ERRNOS
        if rename_unsupported_errnos is None
        else rename_unsupported_errnos
    )
    try:
        do_link(part, candidate)
    except FileExistsError:
        raise
    except OSError as exc:
        if exc.errno in _NO_SPACE_ERRNOS:
            raise
        if not any_falls_back and exc.errno not in unsupported_link:
            raise
    else:
        return None, False
    # No hard links here (an exFAT or FAT Inbox, say). Move the complete part
    # file onto the name with a rename that fails if the name exists, so the
    # name never holds a partial file and no existing file is replaced.
    try:
        do_rename(part, candidate)
    except FileExistsError:
        raise
    except NoReplaceRenameUnavailable:
        pass
    except OSError as exc:
        if exc.errno not in unsupported_rename:
            raise
    else:
        return None, True
    return open_exclusive_private(candidate), False


async def _finish_upload_copy(
    part: Path,
    target: BufferedWriter,
    *,
    sync: bool = False,
    copy_fn: Callable[[Path, BufferedWriter], None] | None = None,
    check_space: Callable[[int], None] | None = None,
    space_recheck_bytes: int = 256 * 1024 * 1024,
    total_bytes: int | None = None,
    on_worker_state: Callable[[bool], None] | None = None,
) -> None:
    loop = asyncio.get_running_loop()
    if copy_fn is None or copy_fn is copy_upload or copy_fn is _DEFAULT_COPY_UPLOAD:
        def run_copy() -> None:
            copy_upload(
                part,
                target,
                sync=sync,
                check_space=check_space,
                space_recheck_bytes=space_recheck_bytes,
                total_bytes=total_bytes,
            )
    else:
        custom_copy = copy_fn

        def run_copy() -> None:
            dup_fd: int | None = None
            dup_exc: Exception | None = None
            if sync:
                try:
                    dup_fd = os.dup(target.fileno())
                except (OSError, ValueError, TypeError, AttributeError) as exc:
                    dup_exc = exc
            try:
                custom_copy(part, target)
                if sync:
                    if not getattr(target, "closed", True):
                        target.flush()
                        os.fsync(target.fileno())
                    elif dup_fd is not None:
                        os.fsync(dup_fd)
                    else:
                        if isinstance(dup_exc, OSError):
                            raise dup_exc
                        raise OSError(
                            errno.EBADF,
                            "Cannot fsync upload destination after custom copy closed it",
                        ) from dup_exc
            finally:
                if dup_fd is not None:
                    with suppress(OSError):
                        os.close(dup_fd)
                if not getattr(target, "closed", True):
                    with suppress(OSError):
                        target.close()

    worker = loop.run_in_executor(None, run_copy)
    if on_worker_state is not None:
        on_worker_state(not worker.cancelled())
    # Cancelling the request does not stop the underlying write. Keep the part
    # and Watch reservation until the worker has finished using both files.
    cancelled: asyncio.CancelledError | None = None
    while not worker.done():
        try:
            await asyncio.wait({worker})
        except asyncio.CancelledError as exc:
            if worker.cancelled():
                if on_worker_state is not None:
                    on_worker_state(False)
                raise
            cancelled = exc
    if worker.cancelled():
        if on_worker_state is not None:
            on_worker_state(False)
        worker.result()
    worker_exc = worker.exception()
    if cancelled is not None:
        if worker_exc is not None:
            raise cancelled from worker_exc
        raise cancelled
    if worker_exc is not None:
        raise worker_exc


def _quarantine_partial_copy(
    candidate: Path,
    copy_identity: tuple[int, int] | None,
    *,
    rename_fn: Callable[[Path, Path], None] | None = None,
    rename_unsupported_errnos: frozenset[int] | None = None,
) -> tuple[Path | None, Literal["quarantined", "retained", "replaced", "missing"]]:
    """Move a failed or cancelled partial copy to a hidden non-mail name if still ours."""
    if copy_identity is None:
        return candidate, "retained"
    try:
        st = candidate.lstat()
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return candidate, "retained"
    if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) != copy_identity:
        return None, "replaced"

    quarantine = candidate.with_name(f".upload-partial-{uuid4().hex}.partial")
    do_rename = rename_noreplace if rename_fn is None else rename_fn
    unsupported_rename = (
        _RENAME_UNSUPPORTED_ERRNOS
        if rename_unsupported_errnos is None
        else rename_unsupported_errnos
    )
    try:
        do_rename(candidate, quarantine)
        return quarantine, "quarantined"
    except NoReplaceRenameUnavailable:
        pass
    except OSError as exc:
        if exc.errno not in unsupported_rename:
            return candidate, "retained"
    try:
        if quarantine.exists(follow_symlinks=False):
            return candidate, "retained"
        os.rename(candidate, quarantine)
    except OSError:
        return candidate, "retained"
    return quarantine, "quarantined"


def _format_publish_error(
    candidate: Path,
    retained_path: Path | None,
    state: str,
    exc: BaseException,
    *,
    started_copy: bool = True,
) -> str:
    prefix = "Upload copy failed" if started_copy else "Upload publication failed before copy"
    artifact = "partial file" if started_copy else "empty destination file"
    if state == "quarantined":
        return f"{prefix}; {artifact} retained at {retained_path}: {exc}"
    if state == "replaced":
        return (
            f"{prefix}; destination {candidate} was replaced by another file "
            f"and left untouched: {exc}"
        )
    if state == "missing":
        return f"{prefix} ({candidate} no longer present): {exc}"
    if state == "cleaned":
        return f"{prefix}; {artifact} was removed: {exc}"
    return f"{prefix}; {artifact} retained at {candidate}: {exc}"


async def _copy_claimed_upload(
    part: Path,
    candidate: Path,
    target: BufferedWriter,
    *,
    reserve_copy: Callable[[Path], AbstractContextManager[None]] | None,
    sync: bool,
    rename_unsupported_errnos: frozenset[int] | None,
    rename_fn: Callable[[Path, Path], None] | None,
    copy_fn: Callable[[Path, BufferedWriter], None] | None,
    check_space: Callable[[int], None] | None,
    space_recheck_bytes: int,
    cleanup_partial_on_no_space: bool,
) -> PublishedUpload:
    copy_identity = fd_identity(target)
    entered = False
    worker_started = False
    pre_copy_space_failed = False
    mid_copy_space_exc: BaseException | None = None

    def _set_worker_started(started: bool) -> None:
        nonlocal worker_started
        worker_started = started

    def _wrapped_check_space(remaining: int) -> None:
        assert check_space is not None
        try:
            check_space(remaining)
        except BaseException as space_exc:
            nonlocal mid_copy_space_exc
            mid_copy_space_exc = space_exc
            raise

    def _handle_failure(exc: BaseException) -> UploadPublishError | None:
        if not worker_started:
            with suppress(OSError):
                target.close()
        is_direct_mid_copy_no_space = (
            exc is mid_copy_space_exc and getattr(exc, "status_code", None) == 507
        )
        cause = exc.__cause__ if isinstance(exc, asyncio.CancelledError) else None
        is_cause_mid_copy_no_space = (
            cause is not None
            and cause is mid_copy_space_exc
            and getattr(cause, "status_code", None) == 507
        )
        is_no_space = (
            is_direct_mid_copy_no_space
            or is_cause_mid_copy_no_space
            or (isinstance(exc, OSError) and exc.errno in _NO_SPACE_ERRNOS)
            or (isinstance(cause, OSError) and cause.errno in _NO_SPACE_ERRNOS)
        )
        retained_path, state = _quarantine_partial_copy(
            candidate,
            copy_identity,
            rename_fn=rename_fn,
            rename_unsupported_errnos=rename_unsupported_errnos,
        )
        if (
            cleanup_partial_on_no_space
            and is_no_space
            and state == "quarantined"
            and retained_path is not None
        ):
            try:
                removed = unlink_if_unchanged(PublishedUpload(retained_path, copy_identity))
            except OSError:
                removed = False
            if removed:
                retained_path = None
                state = "cleaned"
            else:
                try:
                    st = retained_path.lstat()
                except FileNotFoundError:
                    retained_path = None
                    state = "cleaned"
                except OSError:
                    pass
                else:
                    if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) != copy_identity:
                        retained_path = None
                        state = "replaced"
        if isinstance(exc, OSError) or is_direct_mid_copy_no_space:
            err_no = (
                (exc.errno or errno.EIO)
                if isinstance(exc, OSError)
                else errno.ENOSPC
            )
            detail = _format_publish_error(
                candidate,
                retained_path,
                state,
                exc,
                started_copy=worker_started,
            )
            return UploadPublishError(
                err_no,
                detail,
                retained_path=retained_path,
                state=state,
            )
        return None

    try:
        with reserve_copy(candidate) if reserve_copy else nullcontext():
            entered = True
            try:
                part_size = part.stat().st_size
                if check_space is not None:
                    try:
                        check_space(part_size)
                    except BaseException:
                        pre_copy_space_failed = True
                        with suppress(OSError):
                            target.close()
                        removed = False
                        with suppress(OSError):
                            removed = unlink_if_unchanged(
                                PublishedUpload(candidate, copy_identity)
                            )
                        if not removed:
                            _quarantine_partial_copy(
                                candidate,
                                copy_identity,
                                rename_fn=rename_fn,
                                rename_unsupported_errnos=rename_unsupported_errnos,
                            )
                        raise
                await _finish_upload_copy(
                    part,
                    target,
                    sync=sync,
                    copy_fn=copy_fn,
                    check_space=_wrapped_check_space if check_space is not None else None,
                    space_recheck_bytes=space_recheck_bytes,
                    total_bytes=part_size,
                    on_worker_state=_set_worker_started,
                )
            except BaseException as exc:
                if pre_copy_space_failed:
                    raise
                wrapped = _handle_failure(exc)
                if wrapped is not None:
                    raise wrapped from exc
                raise
            # Zero-inode filesystems (copy_identity is None) skip mid-copy
            # swap verification for EML fallback copies; MBOX uploads reject
            # zero-inode staging filesystems before calling publish_upload.
            if copy_identity is not None and stat_identity(candidate) != copy_identity:
                raise UploadPublishError(
                    errno.EEXIST,
                    f"Upload destination {candidate} was replaced during copy and left untouched",
                    retained_path=None,
                    state="replaced",
                )
    except BaseException as exc:
        if not entered:
            wrapped = _handle_failure(exc)
            if wrapped is not None:
                raise wrapped from exc
        raise
    return PublishedUpload(candidate, copy_identity)


async def publish_upload(
    part: Path,
    target_for_index: Callable[[int], Path],
    *,
    max_attempts: int = _MAX_COLLISION_INDEX,
    on_publish: Callable[[Path], None] | None = None,
    on_part_consumed: Callable[[], None] | None = None,
    reserve_copy: Callable[[Path], AbstractContextManager[None]] | None = None,
    sync: bool = False,
    any_link_error_falls_back: bool | None = None,
    link_unsupported_errnos: frozenset[int] | None = None,
    rename_unsupported_errnos: frozenset[int] | None = None,
    link_fn: Callable[[Path, Path], None] | None = None,
    rename_fn: Callable[[Path, Path], None] | None = None,
    copy_fn: Callable[[Path, BufferedWriter], None] | None = None,
    check_space: Callable[[int], None] | None = None,
    space_recheck_bytes: int = 256 * 1024 * 1024,
    cleanup_partial_on_no_space: bool = False,
) -> PublishedUpload:
    """Publish ``part`` at the first free candidate without replacing existing files."""
    part_identity = stat_identity(part)
    for index in range(1, max_attempts + 1):
        candidate = target_for_index(index)
        try:
            target, part_consumed = _claim_upload(
                part,
                candidate,
                any_link_error_falls_back=any_link_error_falls_back,
                link_unsupported_errnos=link_unsupported_errnos,
                rename_unsupported_errnos=rename_unsupported_errnos,
                link_fn=link_fn,
                rename_fn=rename_fn,
            )
        except FileExistsError:
            continue

        if part_consumed and on_part_consumed is not None:
            on_part_consumed()

        if target is None:
            published = PublishedUpload(candidate, part_identity, part_consumed=part_consumed)
        else:
            published = await _copy_claimed_upload(
                part,
                candidate,
                target,
                reserve_copy=reserve_copy,
                sync=sync,
                rename_unsupported_errnos=rename_unsupported_errnos,
                rename_fn=rename_fn,
                copy_fn=copy_fn,
                check_space=check_space,
                space_recheck_bytes=space_recheck_bytes,
                cleanup_partial_on_no_space=cleanup_partial_on_no_space,
            )

        if on_publish is not None:
            on_publish(published.path)
        return published

    raise RuntimeError(f"could not find unique filename after {max_attempts} attempts")
