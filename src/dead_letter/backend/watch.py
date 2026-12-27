"""Watch manager for auto-creating jobs from stable `.eml` files."""

from __future__ import annotations

import asyncio
import errno
import os
import stat
import sys
import unicodedata
from collections import Counter, OrderedDict
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from time import monotonic, time_ns
from typing import Protocol

from watchfiles import Change, DefaultFilter, awatch

from dead_letter.backend.filesystem import (
    FilesystemBrowser,
    expand_user_path,
    path_exists,
    path_is_dir,
    resolve_path,
)
from dead_letter.backend.schemas import ErrorItem
from dead_letter.backend.schemas import JobCreateRequest, JobOptions
from dead_letter.backend.settings import path_is_within
from dead_letter.core.mime import is_appledouble_sidecar


def _is_appledouble(path: Path) -> bool:
    # The caller checked this resolved path against the watch root.
    return is_appledouble_sidecar(path)


def _folded(name: str) -> str:
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", name).casefold())


def _requested_link(path: Path, reported: Path) -> Path:
    """Return the canonical spelling of the link `path` names.

    F_GETPATH may report any hard link of a file, whichever one was opened. An
    upload being published has two (its `.part` name and its `.eml` name), and
    another process opening the first is enough to make macOS report it.
    """
    real = Path(os.path.realpath(path, strict=True))
    if reported == real:
        return reported
    parent = _os_canonical_path(real.parent, directory_only=True)
    if reported.parent == parent and _folded(reported.name) == _folded(real.name):
        return reported
    return parent / real.name


def _os_canonical_path(path: Path, *, directory_only: bool = False) -> Path:
    """Return the filesystem's canonical spelling for an existing path."""
    if sys.platform == "darwin":
        try:
            import fcntl

            get_path = fcntl.F_GETPATH  # type: ignore[attr-defined]
            # Open only directories and regular files: opening a FIFO or device
            # can block the event loop (a FIFO with no writer never returns).
            mode = os.stat(path).st_mode
            if not (stat.S_ISDIR(mode) or (stat.S_ISREG(mode) and not directory_only)):
                raise OSError(errno.EINVAL, "not a directory or regular file", str(path))
            # O_NONBLOCK guards against the path being replaced after the stat.
            flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOCTTY", 0)
            if directory_only:
                flags |= getattr(os, "O_DIRECTORY", 0)
            fd = os.open(path, flags)
        except (ImportError, AttributeError, OSError):
            pass
        else:
            try:
                # F_GETPATH fills a MAXPATHLEN (1024 byte) buffer and NUL-terminates it.
                raw = fcntl.fcntl(fd, get_path, bytes(1024))
                if b"\0" in raw:
                    spelled = os.fsdecode(raw.split(b"\0", 1)[0])
                    if spelled and Path(spelled).is_absolute():
                        # RustNotify rejects surrogate-escaped non-UTF-8 strings.
                        spelled.encode("utf-8")
                        reported = Path(spelled)
                        return _requested_link(path, reported) if stat.S_ISREG(mode) else reported
            except (OSError, UnicodeEncodeError):
                pass
            finally:
                os.close(fd)
    try:
        resolved = os.path.realpath(path, strict=True)
        resolved.encode("utf-8")
        return Path(resolved)
    except (OSError, UnicodeEncodeError):
        return path


def _registration_path(resolved: Path) -> Path:
    """Return the spelling the OS reports for an existing Watch directory.

    Native watchers report events under the filesystem's own spelling of the
    watched directory, which can differ from a user-chosen spelling that names
    the same directory (letter case, Unicode normalization, firmlinks).
    """
    return _os_canonical_path(resolved, directory_only=True)


class _WatchRoot:
    """Map paths below one Watch directory, whichever spelling names them."""

    __slots__ = ("registration", "display", "_stat")

    def __init__(self, registration: Path, display: Path | None = None) -> None:
        self.registration = registration
        self.display = registration if display is None else display
        try:
            root_stat: os.stat_result | None = registration.stat()
        except OSError:
            root_stat = None
        # Volumes without inode information only get the lexical match.
        self._stat = root_stat if root_stat is not None and root_stat.st_ino else None

    def relative(self, candidate: Path) -> Path | None:
        """Return the suffix of `candidate` below this root, or None."""
        if candidate.is_relative_to(self.registration):
            return candidate.relative_to(self.registration)
        if candidate.is_relative_to(self.display):
            return candidate.relative_to(self.display)
        if self._stat is None:
            return None
        for ancestor in (candidate, *candidate.parents):
            try:
                if os.path.samestat(ancestor.stat(), self._stat):
                    return candidate.relative_to(ancestor)
            except OSError:
                continue
        return None

    def key(self, candidate: Path) -> Path | None:
        """Return the canonical spelling of `candidate` below this root, or None."""
        relative = self.relative(candidate)
        if relative is None:
            return None
        joined = self.registration / relative
        if self._stat is None or relative == Path("."):
            return joined
        # Canonicalize existing components below the root so case or NFD aliases
        # of nested folders/files produce the same key as OS events.
        tail: list[str] = []
        current = joined
        while current != self.registration and current != current.parent:
            if current.exists():
                canonical = _os_canonical_path(current)
                if canonical.is_relative_to(self.registration):
                    return canonical.joinpath(*reversed(tail)) if tail else canonical
                break
            tail.append(current.name)
            current = current.parent
        return joined


try:
    from watchfiles._rust_notify import WatchfilesRustInternalError as _RustWatcherError
except ImportError:  # pragma: no cover - depends on the watchfiles build
    _RustWatcherError = None

_PERMISSION_MARKERS = (
    "permission denied",
    "access is denied",
    "os error 13",
    "os error 5",
    "eacces",
    "operation not permitted",
)


def _leaf_exceptions(exc: BaseException) -> Iterator[BaseException]:
    if isinstance(exc, BaseExceptionGroup):
        for inner in exc.exceptions:
            yield from _leaf_exceptions(inner)
    else:
        yield exc


def _is_watcher_error(exc: BaseException) -> bool:
    if _RustWatcherError is not None and isinstance(exc, _RustWatcherError):
        return True
    return type(exc).__name__ == "WatchfilesRustInternalError"


def _watcher_error_clause(exc: BaseException) -> str:
    """Isolate the OS/notify diagnostic clause so pathnames cannot spoof classification."""
    text = str(exc)
    about_idx = text.rfind(" about [")
    if about_idx != -1:
        text = text[:about_idx]
    return text.rsplit(": ", 1)[-1].lower()


def _is_permission_error(exc: BaseException) -> bool:
    if isinstance(exc, OSError):
        return isinstance(exc, PermissionError) or exc.errno in {errno.EACCES, errno.EPERM}
    if _is_watcher_error(exc):
        clause = _watcher_error_clause(exc)
        return any(marker in clause for marker in _PERMISSION_MARKERS)
    return False


class _JobCreator(Protocol):
    async def create_job(self, request: JobCreateRequest, *, origin: str = "manual") -> object: ...


class _EmlFilter(DefaultFilter):
    def __init__(self, root: Path | _WatchRoot | None = None, jobs: _JobCreator | None = None) -> None:
        super().__init__()
        self.root = root if root is None or isinstance(root, _WatchRoot) else _WatchRoot(root)
        self.jobs = jobs

    def in_cabinet(self, path: Path) -> bool:
        cabinet = getattr(self.jobs, "cabinet_root", None)
        return cabinet is not None and path_is_within(path, cabinet)

    def __call__(self, change: Change, path: str) -> bool:
        if not path.lower().endswith(".eml") or not super().__call__(change, path):
            return False
        candidate = Path(path)
        if self.root is not None:
            relative = self.root.relative(candidate)
            if relative is None:
                return False
        else:
            relative = candidate
        if any(part.startswith("_batch-") for part in relative.parts[:-1]):
            return False
        # Cabinet is a directory. Inspect the containing directories so even
        # an unstatable file entry cannot interrupt filtering of other mail.
        if self.in_cabinet(candidate.parent):
            return False
        resolved = candidate.resolve()
        return resolved.parent == candidate.parent or not self.in_cabinet(resolved.parent)


_FileSignature = tuple[int, int, int, int]


def _signature(stat: os.stat_result) -> _FileSignature:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _file_signature(path: Path) -> _FileSignature | None:
    try:
        return _signature(path.stat())
    except OSError:
        return None


@dataclass(slots=True)
class WatchStatus:
    active: bool = False
    path: str | None = None
    files_detected: int = 0
    jobs_created: int = 0
    failed_events: int = 0
    last_error: ErrorItem | None = None
    latest_job_id: str | None = None


class WatchManager:
    """Watch one directory at a time for existing or new stable `.eml` files."""

    def __init__(
        self,
        *,
        browser: FilesystemBrowser,
        dedupe_window_seconds: float = 5.0,
        stable_poll_interval: float = 0.2,
        stable_observations_required: int = 11,
        stable_timeout_seconds: float = 5.0,
        wall_time_ns: Callable[[], int] = time_ns,
        max_concurrent_checks: int = 32,
        max_pending_paths: int = 1024,
        max_recent_paths: int = 4096,
    ) -> None:
        if max_concurrent_checks < 1:
            raise ValueError("max_concurrent_checks must be at least 1")
        if max_pending_paths < max_concurrent_checks:
            raise ValueError("max_pending_paths must be at least max_concurrent_checks")
        if max_recent_paths < 1:
            raise ValueError("max_recent_paths must be at least 1")
        self._browser = browser
        self._dedupe_window_seconds = dedupe_window_seconds
        self._stable_poll_interval = stable_poll_interval
        self._stable_observations_required = stable_observations_required
        self._quiet_period_ns = round((stable_observations_required - 1) * stable_poll_interval * 1_000_000_000)
        self._stable_timeout_seconds = stable_timeout_seconds
        self._wall_time_ns = wall_time_ns
        self._max_concurrent_checks = max_concurrent_checks
        self._max_pending_paths = max_pending_paths
        self._max_recent_paths = max_recent_paths
        self._task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None
        self._status = WatchStatus()
        self._file_filter = _EmlFilter()
        self._root: _WatchRoot | None = None
        self._upload_paths: Counter[Path] = Counter()
        self._upload_path_keys: Counter[Path] = Counter()
        self._recent_paths: OrderedDict[Path, tuple[float, _FileSignature | None]] = OrderedDict()
        self._dot_underscore_paths: set[Path] = set()
        self._snapshot_dot_underscore: set[Path] = set()

    def status(self) -> WatchStatus:
        return WatchStatus(
            active=self._status.active,
            path=self._status.path,
            files_detected=self._status.files_detected,
            jobs_created=self._status.jobs_created,
            failed_events=self._status.failed_events,
            last_error=self._status.last_error.model_copy(deep=True) if self._status.last_error else None,
            latest_job_id=self._status.latest_job_id,
        )

    @contextmanager
    def reserve_upload(self, path: Path) -> Iterator[None]:
        """Cover a visible upload for the entire copy, even across Watch startup."""
        self._upload_paths[path] += 1
        self._upload_path_keys[self._key(path)] += 1
        try:
            yield
        finally:
            self._upload_paths[path] -= 1
            if not self._upload_paths[path]:
                del self._upload_paths[path]
            if not self._upload_paths:
                self._upload_path_keys.clear()
            else:
                current_key = self._key(path)
                if self._upload_path_keys[current_key] <= 1:
                    self._upload_path_keys.pop(current_key, None)
                else:
                    self._upload_path_keys[current_key] -= 1
            # A final change may still be in the filesystem event queue.
            self._remember_recent_path(path)

    def _reindex_upload_path_keys(self) -> None:
        reindexed: Counter[Path] = Counter()
        for upload_path, count in self._upload_paths.items():
            reindexed[self._key(upload_path)] += count
        self._upload_path_keys = reindexed

    def _key(self, path: Path) -> Path:
        """Spell a path below the active Watch root as the watcher reports it."""
        if self._root is None:
            return path
        key = self._root.key(path)
        return path if key is None else key

    def _is_reserved_upload(self, key: Path) -> bool:
        return key in self._upload_paths or key in self._upload_path_keys

    def suppress_path(self, path: str | Path) -> None:
        resolved = Path(path).expanduser().resolve()
        if self._status.active and self._root is not None and self._root.relative(resolved) is None:
            return
        self._remember_recent_path(resolved)

    def release_suppressed_path(self, path: str | Path) -> None:
        """Withdraw a suppression whose upload did not become a job."""
        self._recent_paths.pop(self._key(Path(path).expanduser().resolve()), None)

    async def start(self, path: str, options: dict[str, object], job_manager: _JobCreator) -> None:
        # A previous session whose task is still shutting down (an unfinished
        # stop(), or awatch() ending on its own) still owns this manager's state.
        if self._status.active or (self._task is not None and not self._task.done()):
            raise RuntimeError("watch session already active")

        raw_path = expand_user_path(path)
        if raw_path.is_absolute():
            resolved = resolve_path(raw_path)
        else:
            normalized_path = self._browser.normalize_relative(path)
            resolved = self._browser.resolve_relative(normalized_path)
        if not path_exists(resolved):
            raise FileNotFoundError(f"path does not exist: {path}")
        if not path_is_dir(resolved):
            raise ValueError(f"path is not a directory: {path}")

        job_options = JobOptions.model_validate(options)
        # Register and key paths with the spelling the OS reports; status keeps
        # the user's spelling, which the UI compares with the saved Inbox.
        watch_dir = _registration_path(resolved)
        self._root = _WatchRoot(watch_dir, resolved)
        self._reindex_upload_path_keys()
        self._file_filter = _EmlFilter(self._root, job_manager)
        self._recent_paths.clear()
        self._dot_underscore_paths.clear()
        self._snapshot_dot_underscore.clear()
        self._stop_event = asyncio.Event()
        self._status = WatchStatus(active=True, path=str(resolved))
        snapshot_taken = asyncio.Event()
        task = asyncio.create_task(self._watch_loop(watch_dir, job_options, job_manager, snapshot_taken))
        self._task = task
        # Return once live monitoring is registered and the startup snapshot has
        # been taken after it, so a file created after start() returns is seen by
        # the live watcher rather than falling between the snapshot and awatch().
        snapshot_wait = asyncio.create_task(snapshot_taken.wait())
        try:
            await asyncio.wait({snapshot_wait, task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            snapshot_wait.cancel()

    async def stop(self) -> None:
        task = self._task
        stop_event = self._stop_event
        if task is None and stop_event is None:
            return

        if stop_event is not None:
            stop_event.set()
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=5.0)
            except (TimeoutError, asyncio.CancelledError):
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            except Exception as exc:  # pragma: no cover - defensive shutdown guard
                self._record_failure(None, exc)

        # A newer session may have started while this stop() was awaiting the
        # old task; its state is not this stop()'s to clear.
        if self._task is not task or self._stop_event is not stop_event:
            return
        self._status.active = False
        self._task = None
        self._stop_event = None

    async def _watch_loop(
        self,
        directory: Path,
        options: JobOptions,
        job_manager: _JobCreator,
        snapshot_taken: asyncio.Event,
    ) -> None:
        if self._stop_event is None:
            raise RuntimeError("watch stop event is not initialized")
        stop_event = self._stop_event
        status = self._status
        queue: asyncio.Queue[Path | None] = asyncio.Queue(maxsize=self._max_pending_paths)
        pending: set[Path] = set()
        in_flight: dict[Path, bool] = {}
        workers = [
            asyncio.create_task(self._stability_worker(queue, pending, in_flight, options, job_manager))
            for _ in range(self._max_concurrent_checks)
        ]
        live_task: asyncio.Task[None] | None = None
        cancelled = False

        try:
            # watchfiles registers the OS watch in RustNotify's constructor, which
            # awatch() calls synchronously on its first step, before its first
            # suspension. live_started is set in that same step, so once it is
            # set (or the task has ended) live monitoring is registered and the
            # startup snapshot below cannot miss a file the watcher also misses.
            live_started = asyncio.Event()
            live_task = asyncio.create_task(
                self._consume_live_events(directory, queue, pending, in_flight, stop_event, live_started)
            )
            while not live_started.is_set() and not live_task.done():
                await asyncio.sleep(0)
            if live_task.done():
                await live_task
                return

            startup_paths = await asyncio.to_thread(self._snapshot_existing_eml_files, directory)
            snapshot_dot_underscore = self._snapshot_dot_underscore
            self._snapshot_dot_underscore = set()
            snapshot_taken.set()
            for candidate in self._drop_recent_duplicates(startup_paths, monotonic()):
                if stop_event.is_set():
                    break
                if candidate in snapshot_dot_underscore:
                    self._dot_underscore_paths.add(candidate)
                await self._enqueue_candidate(candidate, queue, pending, in_flight)

            await live_task
        except asyncio.CancelledError:
            cancelled = True
        except BaseExceptionGroup as exc:
            cancelled_group, rest = exc.split(asyncio.CancelledError)
            if cancelled_group is not None:
                cancelled = True
            if rest is not None:
                ordinary, fatal = rest.split(Exception)
                if ordinary is not None:
                    self._record_failure(None, ordinary)
                if fatal is not None:
                    raise fatal from None
        except Exception as exc:  # pragma: no cover - defensive watcher guard
            self._record_failure(None, exc)
        finally:
            status.active = False
            await self._shutdown_workers(queue, workers, live_task, cancel=cancelled)
            self._dot_underscore_paths.clear()
            self._snapshot_dot_underscore.clear()

    async def _consume_live_events(
        self,
        directory: Path,
        queue: asyncio.Queue[Path | None],
        pending: set[Path],
        in_flight: dict[Path, bool],
        stop_event: asyncio.Event,
        started: asyncio.Event,
    ) -> None:
        started.set()
        async for changes in awatch(
            directory,
            watch_filter=self._file_filter,
            stop_event=stop_event,
            debounce=300,
            step=75,
        ):
            received_at = monotonic()
            raw_paths = [
                Path(changed_path)
                for change_type, changed_path in sorted(changes, key=lambda item: item[1])
                if change_type in {Change.added, Change.modified}
            ]
            received: list[Path] = []
            batch_dot_underscore: set[Path] = set()
            for raw_path in raw_paths:
                resolved = self._key(raw_path.resolve())
                received.append(resolved)
                if raw_path.name.startswith("._"):
                    batch_dot_underscore.add(resolved)
            for candidate in self._drop_recent_duplicates(received, received_at):
                if candidate in batch_dot_underscore:
                    self._dot_underscore_paths.add(candidate)
                await self._enqueue_candidate(candidate, queue, pending, in_flight)

    async def _enqueue_candidate(
        self,
        candidate: Path,
        queue: asyncio.Queue[Path | None],
        pending: set[Path],
        in_flight: dict[Path, bool],
    ) -> None:
        # Callers have already judged suppression for the batch this path came
        # in; the wait for queue space below does not judge it again.
        if candidate in pending:
            # A check already running may have sampled the file before this
            # change; flag it so the worker checks again if it does not submit.
            if candidate in in_flight:
                in_flight[candidate] = True
            return
        pending.add(candidate)
        await queue.put(candidate)

    async def _stability_worker(
        self,
        queue: asyncio.Queue[Path | None],
        pending: set[Path],
        in_flight: dict[Path, bool],
        options: JobOptions,
        job_manager: _JobCreator,
    ) -> None:
        recheck: Path | None = None
        while True:
            if recheck is not None and queue.full():
                # Rescheduling never waits for queue space: take the head of the
                # full queue, and the recheck takes the slot that frees.
                candidate = queue.get_nowait()
                queue.put_nowait(recheck)
            else:
                if recheck is not None:
                    queue.put_nowait(recheck)
                candidate = await queue.get()
            recheck = None
            if candidate is None:
                return
            try:
                # One check per dequeue. A check that ends without submitting
                # runs again only if an event arrived during it, and then from
                # the back of the queue (still pending, so never queued twice),
                # so a file that keeps changing cannot hold this worker while
                # other candidates wait. A failed check has already waited a
                # poll interval after its last sample, so a recheck taken
                # straight back off the queue does not sample any sooner.
                in_flight[candidate] = False
                if self._stop_event is None or self._stop_event.is_set():
                    continue
                submitted = await self._process_candidate(candidate, options, job_manager)
                if not submitted and in_flight[candidate]:
                    recheck = candidate
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._record_failure(candidate, exc)
            finally:
                in_flight.pop(candidate, None)
                if recheck is None:
                    pending.discard(candidate)
                    self._dot_underscore_paths.discard(candidate)

    async def _shutdown_workers(
        self,
        queue: asyncio.Queue[Path | None],
        workers: list[asyncio.Task[None]],
        live_task: asyncio.Task[None] | None,
        *,
        cancel: bool,
    ) -> None:
        children = [*workers, *([live_task] if live_task is not None else [])]
        if live_task is not None:
            live_task.cancel()
        if cancel:
            for child in children:
                child.cancel()
        else:
            # Drop queued candidates, then let each worker finish its in-flight
            # candidate (stability checks return early once stop is requested)
            # and exit on a sentinel; a recheck it reschedules lands behind the
            # sentinels and is dropped too.
            while not queue.empty():
                queue.get_nowait()
            for _ in workers:
                queue.put_nowait(None)
        try:
            await asyncio.gather(*children, return_exceptions=True)
        except asyncio.CancelledError:
            for child in children:
                child.cancel()
            await asyncio.gather(*children, return_exceptions=True)
            raise

    async def _wait_for_stable_file(self, path: Path) -> Path | None:
        deadline = monotonic() + self._stable_timeout_seconds
        previous_signature: _FileSignature | None = None
        stable_observations = 0

        while monotonic() < deadline:
            if self._stop_event is not None and self._stop_event.is_set():
                return None
            try:
                file_stat = path.stat()
                if not stat.S_ISREG(file_stat.st_mode):
                    previous_signature = None
                    stable_observations = 0
                    await asyncio.sleep(self._stable_poll_interval)
                    continue
                signature = _signature(file_stat)
                if signature == previous_signature:
                    stable_observations += 1
                    # A matching second sample can use time already spent
                    # quiet before this worker picked up the file.
                    if (
                        stable_observations >= self._stable_observations_required
                        or self._wall_time_ns() - file_stat.st_mtime_ns >= self._quiet_period_ns
                    ):
                        return path.resolve()
                else:
                    previous_signature = signature
                    stable_observations = 1
            except OSError:
                previous_signature = None
                stable_observations = 0
                await asyncio.sleep(self._stable_poll_interval)
                continue

            await asyncio.sleep(self._stable_poll_interval)

        return None

    async def _process_candidate(
        self,
        candidate: Path,
        options: JobOptions,
        job_manager: _JobCreator,
    ) -> bool:
        """Check one candidate; return True once it no longer needs a recheck."""
        if self._is_recent_duplicate(candidate):
            return True

        stable_path = await self._wait_for_stable_file(candidate)
        if stable_path is None:
            return False
        stable_path = self._key(stable_path)
        root = self._active_root()
        relative = None if root is None else root.relative(stable_path)
        if (
            relative is None
            or any(part.startswith("_batch-") for part in relative.parts[:-1])
            or self._file_filter.in_cabinet(stable_path)
        ):
            return True
        if (
            candidate.name.startswith("._")
            or stable_path.name.startswith("._")
            or candidate in self._dot_underscore_paths
        ):
            try:
                if await asyncio.to_thread(_is_appledouble, stable_path):
                    return True
            except FileNotFoundError:
                return True
        if self._is_recent_duplicate(stable_path):
            return True

        signature = self._remember_recent_path(stable_path)
        self._status.files_detected += 1
        request = JobCreateRequest(
            mode="file",
            input_path=str(self._display_path(stable_path)),
            options=options,
        )
        created_job = await job_manager.create_job(request, origin="watch")
        self._status.jobs_created += 1
        latest_job_id = getattr(created_job, "id", None)
        if isinstance(latest_job_id, str) and latest_job_id:
            self._status.latest_job_id = latest_job_id
        # A new version may have arrived while admission was awaiting the
        # job manager. Let its pending event schedule a fresh stability check.
        current = _file_signature(stable_path)
        return current is None or current == signature

    def _snapshot_existing_eml_files(self, directory: Path) -> list[Path]:
        dir_filter = DefaultFilter()
        file_filter = self._file_filter
        startup_paths: list[Path] = []
        dot_underscore: set[Path] = set()

        for root, dirnames, filenames in os.walk(directory, topdown=True):
            root_path = Path(root)
            dirnames[:] = sorted(
                name
                for name in dirnames
                if dir_filter(Change.added, str(root_path / name)) and not name.startswith("_batch-")
                and not file_filter.in_cabinet(root_path / name)
            )
            for name in sorted(filenames):
                candidate = root_path / name
                if not file_filter(Change.added, str(candidate)):
                    continue
                resolved = self._key(candidate.resolve())
                if name.startswith("._"):
                    dot_underscore.add(resolved)
                startup_paths.append(resolved)

        self._snapshot_dot_underscore = dot_underscore
        return startup_paths

    def _drop_recent_duplicates(self, paths: Iterable[Path], received_at: float) -> list[Path]:
        """Judge a received batch: drop paths suppressed or inside the dedupe window.

        Suppression (an upload /api/import already turned into a job) is judged
        for every path of the batch before any of them waits for queue space, so
        a path suppressed on receipt stays dropped even if its window ends while
        an earlier path of the batch waits.
        """
        self._expire_recent_paths(received_at)
        return [path for path in paths if not self._is_recent_duplicate(path, received_at)]

    def _expire_recent_paths(self, now: float) -> None:
        # Entries are ordered by their latest observation, including renewals.
        while self._recent_paths:
            oldest, _ = next(iter(self._recent_paths.values()))
            if now - oldest < self._dedupe_window_seconds:
                break
            self._recent_paths.popitem(last=False)

    def _is_recent_duplicate(self, path: Path, received_at: float | None = None) -> bool:
        key = self._key(path)
        if self._is_reserved_upload(key):
            return True
        entry = self._recent_paths.get(key)
        if entry is None:
            return False
        seen_at, signature = entry
        now = monotonic() if received_at is None else received_at
        return now - seen_at < self._dedupe_window_seconds and _file_signature(path) == signature

    def _remember_recent_path(self, path: Path) -> _FileSignature | None:
        now = monotonic()
        self._expire_recent_paths(now)
        signature = _file_signature(path)
        key = self._key(path)
        self._recent_paths[key] = (now, signature)
        self._recent_paths.move_to_end(key)
        while len(self._recent_paths) > self._max_recent_paths:
            self._recent_paths.popitem(last=False)
        return signature

    def _active_root(self) -> _WatchRoot | None:
        if self._status.path is None:
            return None
        if self._root is None or str(self._root.display) != self._status.path:
            return _WatchRoot(Path(self._status.path).resolve())
        return self._root

    def _is_within_active_watch_root(self, path: Path) -> bool:
        root = self._active_root()
        return root is not None and root.relative(path) is not None

    def _display_path(self, path: Path) -> Path:
        """Spell a path below the Watch root with the user's chosen root spelling."""
        root = self._root
        relative = None if root is None else root.relative(path)
        return path if root is None or relative is None else root.display / relative

    def _record_failure(self, path: Path | None, exc: BaseException) -> None:
        # Watcher failures arrive wrapped in (possibly nested) exception groups
        # whose own message says nothing; report the leaf that caused them.
        leaves = list(_leaf_exceptions(exc)) or [exc]
        leaf = next((item for item in leaves if _is_permission_error(item)), leaves[0])
        if path is not None:
            error_path: str | None = str(path.resolve())
        elif isinstance(leaf, OSError) and leaf.filename:
            error_path = str(leaf.filename)
        else:
            error_path = None
        detail = str(leaf) or leaf.__class__.__name__
        if _is_permission_error(leaf):
            code = "watch_permission_denied"
            context_path = error_path or self._status.path
            if context_path and context_path not in detail:
                message = f"Watch cannot read {context_path}: {detail}"
            else:
                message = f"Watch cannot read a path below the watched folder: {detail}"
        else:
            code = "watch_processing_error"
            message = detail
        self._status.failed_events += 1
        self._status.last_error = ErrorItem(
            path=error_path,
            code=code,
            message=message,
            stage="backend",
        )
