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
from uuid import uuid4

from dead_letter.core._rename import NoReplaceRenameUnavailable, rename_noreplace

_MAX_COLLISION_INDEX = 10_000
_COPY_CHUNK_SIZE = 1024 * 1024

_LINK_UNSUPPORTED_ERRNOS = frozenset(
    code
    for name in ("EPERM", "ENOTSUP", "EOPNOTSUPP", "ENOSYS", "EMLINK", "EXDEV", "EACCES")
    if (code := getattr(errno, name, None)) is not None
)
# On Windows, CPython reports a failed os.link as EINVAL or EACCES whatever the
# cause, so only FileExistsError is conclusive there; any other link error
# moves on to the next step, neither of which replaces an existing file.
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


class UploadPublishError(OSError):
    """Upload publication failed after opening the destination; a file may remain."""

    def __init__(
        self,
        errno_value: int,
        message: str,
        *,
        retained_path: Path | None = None,
    ) -> None:
        super().__init__(errno_value, message)
        self.retained_path = retained_path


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


def copy_upload(part: Path, target: BufferedWriter, *, sync: bool = False) -> None:
    """Copy ``part`` into ``target``, closing ``target`` in the worker thread."""
    # The worker owns the destination, including its final flush, sync and close.
    with target, part.open("rb") as source:
        shutil.copyfileobj(source, target, _COPY_CHUNK_SIZE)
        if sync:
            target.flush()
            os.fsync(target.fileno())


def _copy_upload_synced(part: Path, target: BufferedWriter) -> None:
    copy_upload(part, target, sync=True)


def _claim_upload(
    part: Path,
    candidate: Path,
    *,
    any_link_error_falls_back: bool | None = None,
    link_unsupported_errnos: frozenset[int] | None = None,
    rename_unsupported_errnos: frozenset[int] | None = None,
    link_fn: Callable[[Path, Path], None] | None = None,
    rename_fn: Callable[[Path, Path], None] | None = None,
) -> BufferedWriter | None:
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
        if not any_falls_back and exc.errno not in unsupported_link:
            raise
    else:
        return None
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
        return None
    return candidate.open("xb")


async def _finish_upload_copy(
    part: Path,
    target: BufferedWriter,
    *,
    sync: bool = False,
    copy_fn: Callable[[Path, BufferedWriter], None] | None = None,
) -> None:
    loop = asyncio.get_running_loop()
    if copy_fn is None or copy_fn is copy_upload:
        fn = _copy_upload_synced if sync else copy_upload
    else:
        fn = copy_fn
    worker = loop.run_in_executor(None, fn, part, target)
    # Cancelling the request does not stop the underlying write. Keep the part
    # and Watch reservation until the worker has finished using both files.
    cancelled: asyncio.CancelledError | None = None
    while not worker.done():
        try:
            await asyncio.wait({worker})
        except asyncio.CancelledError as exc:
            if worker.cancelled():
                raise
            cancelled = exc
    worker_exc = worker.exception() if not worker.cancelled() else None
    if cancelled is not None:
        if worker_exc is not None:
            raise cancelled from worker_exc
        raise cancelled
    if worker_exc is not None:
        raise worker_exc
    if worker.cancelled():
        worker.result()


def _quarantine_partial_copy(
    candidate: Path,
    copy_identity: tuple[int, int] | None,
    *,
    rename_fn: Callable[[Path, Path], None] | None = None,
    rename_unsupported_errnos: frozenset[int] | None = None,
) -> Path | None:
    """Move a failed or cancelled partial copy to a hidden non-mail name if still ours."""
    if copy_identity is None:
        return candidate
    try:
        st = candidate.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return candidate
    if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) != copy_identity:
        return candidate

    quarantine = candidate.with_name(f".{candidate.name}.{uuid4().hex}.partial")
    do_rename = rename_noreplace if rename_fn is None else rename_fn
    unsupported_rename = (
        _RENAME_UNSUPPORTED_ERRNOS
        if rename_unsupported_errnos is None
        else rename_unsupported_errnos
    )
    try:
        do_rename(candidate, quarantine)
        return quarantine
    except NoReplaceRenameUnavailable:
        pass
    except OSError as exc:
        if exc.errno not in unsupported_rename:
            return candidate
    try:
        if quarantine.exists(follow_symlinks=False):
            return candidate
        os.rename(candidate, quarantine)
    except OSError:
        return candidate
    return quarantine


async def publish_upload(
    part: Path,
    target_for_index: Callable[[int], Path],
    *,
    max_attempts: int = _MAX_COLLISION_INDEX,
    on_publish: Callable[[Path], None] | None = None,
    reserve_copy: Callable[[Path], AbstractContextManager[None]] | None = None,
    sync: bool = False,
    any_link_error_falls_back: bool | None = None,
    link_unsupported_errnos: frozenset[int] | None = None,
    rename_unsupported_errnos: frozenset[int] | None = None,
    link_fn: Callable[[Path, Path], None] | None = None,
    rename_fn: Callable[[Path, Path], None] | None = None,
    copy_fn: Callable[[Path, BufferedWriter], None] | None = None,
) -> PublishedUpload:
    """Publish ``part`` at the first free candidate without replacing existing files."""
    part_identity = stat_identity(part)
    for index in range(1, max_attempts + 1):
        candidate = target_for_index(index)
        try:
            target = _claim_upload(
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

        if target is None:
            published = PublishedUpload(candidate, part_identity)
        else:
            copy_identity = fd_identity(target)
            entered = False
            try:
                with reserve_copy(candidate) if reserve_copy else nullcontext():
                    entered = True
                    try:
                        await _finish_upload_copy(part, target, sync=sync, copy_fn=copy_fn)
                    except BaseException as exc:
                        retained = _quarantine_partial_copy(
                            candidate,
                            copy_identity,
                            rename_fn=rename_fn,
                            rename_unsupported_errnos=rename_unsupported_errnos,
                        )
                        if isinstance(exc, OSError):
                            if retained is not None and retained != candidate:
                                detail = f"Upload copy failed; partial file retained at {retained}: {exc}"
                            else:
                                detail = f"Upload copy failed at {candidate}: {exc}"
                            raise UploadPublishError(
                                exc.errno or errno.EIO,
                                detail,
                                retained_path=retained,
                            ) from exc
                        raise
            except BaseException:
                if not entered:
                    with suppress(OSError):
                        target.close()
                raise
            published = PublishedUpload(candidate, copy_identity)

        if on_publish is not None:
            on_publish(published.path)
        return published

    raise RuntimeError(f"could not find unique filename after {max_attempts} attempts")
