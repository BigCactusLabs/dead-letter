"""Watch manager for converting stable `.eml` files arriving in a directory."""

from __future__ import annotations

import asyncio
import errno
import os
import stat
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from time import monotonic, time_ns
from typing import Protocol

from watchfiles import Change, DefaultFilter, awatch

from dead_letter.backend.filesystem import (
    _os_canonical_path,
    canonicalize_existing_prefix,
    expand_user_path,
    is_link,
    path_exists,
    path_is_dir,
    path_is_within,
    resolve_path,
)
from dead_letter.core.mime import CandidateChangedError, NotRegularFileError, is_appledouble_sidecar
from dead_letter.core.types import ConvertOptions


def _is_appledouble(path: Path) -> bool:
    # The caller checked this resolved path against the watch root.
    return is_appledouble_sidecar(path)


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
        # Volumes without inode information get the OS spelling instead.
        self._stat = root_stat if root_stat is not None and root_stat.st_ino else None

    def relative(self, candidate: Path) -> Path | None:
        """Return the suffix of `candidate` below this root, or None."""
        if candidate.is_relative_to(self.registration):
            return candidate.relative_to(self.registration)
        if candidate.is_relative_to(self.display):
            return candidate.relative_to(self.display)
        if self._stat is None:
            canonical = canonicalize_existing_prefix(candidate)
            return canonical.relative_to(self.registration) if canonical.is_relative_to(self.registration) else None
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
            if os.path.exists(current):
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


class _FileProcessor(Protocol):
    async def process_file(self, path: Path, options: ConvertOptions) -> object: ...


class _EmlFilter(DefaultFilter):
    def __init__(self, root: Path | _WatchRoot | None = None, output_root: Path | None = None) -> None:
        super().__init__()
        self.root = root if root is None or isinstance(root, _WatchRoot) else _WatchRoot(root)
        self.output_root = None if output_root is None else canonicalize_existing_prefix(output_root)

    def in_output(self, path: Path) -> bool:
        if self.output_root is None:
            return False
        if path.is_relative_to(self.output_root):
            return True
        # The root is fully resolved: a link there replaced the output
        # directory, and its target is not the output.
        return not is_link(self.output_root) and path_is_within(path, self.output_root)

    def allows_resolved_target(self, resolved: Path, change: Change = Change.added) -> bool:
        """Whether the file a candidate resolves to is itself selectable."""
        if resolved.suffix.lower() != ".eml":
            return False
        target: Path | None = resolved
        if self.root is not None:
            # Ignored directory names above the watched directory do not count.
            target = self.root.relative(resolved)
            if target is None:
                return False
        return DefaultFilter.__call__(self, change, str(target)) and not self.in_output(resolved.parent)

    def __call__(self, change: Change, path: str) -> bool:
        if not path.lower().endswith(".eml"):
            return False
        candidate = Path(path)
        try:
            if self.root is not None:
                relative = self.root.relative(candidate)
                if relative is None or not super().__call__(change, str(relative)):
                    return False
            elif not super().__call__(change, path):
                return False
            # Output is a directory. Inspect containing directories so an unstatable
            # file entry cannot interrupt filtering of other mail.
            if self.in_output(candidate.parent):
                return False
            return self.allows_resolved_target(resolve_path(candidate), change)
        except (OSError, RuntimeError, ValueError):
            return False


_FileSignature = tuple[int, int, int, int]


# When a batch arrived, its canonical paths, and those reported as ``._*``.
_LiveBatch = tuple[float, list[Path], set[Path]]


def _signature(file_stat: os.stat_result) -> _FileSignature:
    return file_stat.st_dev, file_stat.st_ino, file_stat.st_size, file_stat.st_mtime_ns


def _file_signature(path: Path) -> _FileSignature | None:
    try:
        return _signature(path.stat())
    except OSError:
        return None


@dataclass(frozen=True, slots=True)
class AdmittedOutcome:
    """What ``process_admitted_file`` did with a source that was found stable."""

    admitted: bool
    result: object = None
    # A refused source was replaced by another file that may still be converted.
    recheck: bool = False


@dataclass(frozen=True, slots=True)
class WatchError:
    path: str | None
    code: str
    message: str
    stage: str = "watch"


@dataclass(slots=True)
class WatchStatus:
    active: bool = False
    path: str | None = None
    output_path: str | None = None
    files_detected: int = 0
    files_processed: int = 0
    failed_events: int = 0
    last_error: WatchError | None = None
    watcher_failed: bool = False


class WatchManager:
    """Watch one directory at a time for existing or new stable `.eml` files."""

    def __init__(
        self,
        *,
        dedupe_window_seconds: float | None = None,
        stable_poll_interval: float = 0.2,
        stable_observations_required: int = 11,
        stable_timeout_seconds: float = 5.0,
        wall_time_ns: Callable[[], int] = time_ns,
        max_concurrent_checks: int = 32,
        max_pending_paths: int = 1024,
        max_recent_paths: int = 4096,
        on_error: Callable[[WatchError], None] | None = None,
    ) -> None:
        if max_concurrent_checks < 1:
            raise ValueError("max_concurrent_checks must be at least 1")
        if max_pending_paths < max_concurrent_checks:
            raise ValueError("max_pending_paths must be at least max_concurrent_checks")
        if max_recent_paths < 1:
            raise ValueError("max_recent_paths must be at least 1")
        if dedupe_window_seconds is not None and dedupe_window_seconds < 0:
            raise ValueError("dedupe_window_seconds must be non-negative")
        self._dedupe_window_seconds = dedupe_window_seconds
        self._stable_poll_interval = stable_poll_interval
        self._stable_observations_required = stable_observations_required
        self._quiet_period_ns = round((stable_observations_required - 1) * stable_poll_interval * 1_000_000_000)
        self._stable_timeout_seconds = stable_timeout_seconds
        self._wall_time_ns = wall_time_ns
        self._max_concurrent_checks = max_concurrent_checks
        self._max_pending_paths = max_pending_paths
        self._max_recent_paths = max_recent_paths
        self._on_error = on_error
        self._task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None
        self._status = WatchStatus()
        self._file_filter = _EmlFilter()
        self._root: _WatchRoot | None = None
        self._recent_paths: OrderedDict[Path, tuple[float, _FileSignature | None]] = OrderedDict()
        self._dot_underscore_paths: set[Path] = set()
        self._snapshot_dot_underscore: set[Path] = set()

    def status(self) -> WatchStatus:
        return WatchStatus(
            active=self._status.active,
            path=self._status.path,
            output_path=self._status.output_path,
            files_detected=self._status.files_detected,
            files_processed=self._status.files_processed,
            failed_events=self._status.failed_events,
            last_error=replace(self._status.last_error) if self._status.last_error else None,
            watcher_failed=self._status.watcher_failed,
        )

    def _key(self, path: Path) -> Path:
        """Spell a path below the active Watch root as the watcher reports it."""
        if self._root is None:
            return path
        key = self._root.key(path)
        return path if key is None else key

    async def start(
        self,
        path: str | Path,
        options: ConvertOptions,
        processor: _FileProcessor,
        *,
        output_root: str | Path | None = None,
        include_existing: bool = True,
        on_started: Callable[[], None] | None = None,
    ) -> None:
        """Start watching ``path``.

        ``on_started`` is called once live monitoring is registered and before
        any file is submitted; it is not called when startup fails or a stop
        was already requested.
        """
        # A previous session whose task is still shutting down (an unfinished
        # stop(), or awatch() ending on its own) still owns this manager's state.
        if self._status.active or (self._task is not None and not self._task.done()):
            raise RuntimeError("watch session already active")

        raw_path = expand_user_path(path, label="input directory")
        resolved = resolve_path(raw_path)
        if not path_exists(resolved):
            raise FileNotFoundError(f"path does not exist: {path}")
        if not path_is_dir(resolved):
            raise ValueError(f"path is not a directory: {path}")

        resolved_output: Path | None = None
        if output_root is not None:
            resolved_output = resolve_path(expand_user_path(output_root, label="output directory"))
            if path_is_within(canonicalize_existing_prefix(resolved), canonicalize_existing_prefix(resolved_output)):
                raise ValueError("watch directory cannot be the same as or inside the output directory")

        # Register and key paths with the spelling the OS reports; status keeps
        # the user's resolved spelling.
        watch_dir = _registration_path(resolved)
        self._root = _WatchRoot(watch_dir, resolved)
        self._file_filter = _EmlFilter(self._root, resolved_output)
        self._recent_paths.clear()
        self._dot_underscore_paths.clear()
        self._snapshot_dot_underscore.clear()
        self._stop_event = asyncio.Event()
        self._status = WatchStatus(
            active=True,
            path=str(resolved),
            output_path=None if resolved_output is None else str(resolved_output),
        )
        snapshot_taken = asyncio.Event()
        task = asyncio.create_task(
            self._watch_loop(
                watch_dir,
                options,
                processor,
                snapshot_taken,
                include_existing=include_existing,
                on_started=on_started,
            )
        )
        self._task = task
        # Return once live monitoring is registered and the startup snapshot has
        # been taken after it, so a file created after start() returns is seen by
        # the live watcher rather than falling between the snapshot and awatch().
        snapshot_wait = asyncio.create_task(snapshot_taken.wait())
        try:
            await asyncio.wait({snapshot_wait, task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            snapshot_wait.cancel()

    async def wait(self) -> None:
        """Wait until the active watch loop ends (via stop() or watcher exit)."""
        task = self._task
        if task is not None:
            await asyncio.shield(task)

    def request_stop(self) -> None:
        """Signal the active watch loop to stop without awaiting teardown."""
        if self._stop_event is not None:
            self._stop_event.set()

    def stop_requested(self) -> bool:
        return self._stop_event is not None and self._stop_event.is_set()

    def fail_session(self, exc: Exception) -> None:
        """Record an error that no later file can recover from, and stop."""
        self._record_fatal(exc)
        self.request_stop()

    def _record_fatal(self, exc: BaseException) -> None:
        self._status.watcher_failed = True
        self.request_stop()
        self._record_failure(None, exc)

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
                self._record_fatal(exc)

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
        options: ConvertOptions,
        processor: _FileProcessor,
        snapshot_taken: asyncio.Event,
        *,
        include_existing: bool,
        on_started: Callable[[], None] | None = None,
    ) -> None:
        if self._stop_event is None:
            raise RuntimeError("watch stop event is not initialized")
        stop_event = self._stop_event
        status = self._status
        queue: asyncio.Queue[Path | None] = asyncio.Queue(maxsize=self._max_pending_paths)
        pending: set[Path] = set()
        in_flight: dict[Path, bool] = {}
        workers = [
            asyncio.create_task(self._stability_worker(queue, pending, in_flight, options, processor))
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
            # Arrivals coalesce here (bounded to max_pending_paths) until
            # startup files are queued ahead of them.
            startup_released = asyncio.Event()
            draining_buffered = asyncio.Event()
            buffered_live: OrderedDict[Path, tuple[float, bool]] = OrderedDict()
            live_task = asyncio.create_task(
                self._consume_live_events(
                    directory,
                    queue,
                    pending,
                    in_flight,
                    stop_event,
                    live_started,
                    startup_released,
                    draining_buffered,
                    buffered_live,
                )
            )
            while not live_started.is_set() and not live_task.done():
                await asyncio.sleep(0)
            if live_task.done():
                await live_task
                return

            startup_paths: list[Path] = []
            if include_existing:
                startup_paths = await asyncio.to_thread(self._snapshot_existing_eml_files, directory)
            startup_dot_underscore = self._snapshot_dot_underscore
            self._snapshot_dot_underscore = set()
            if live_task.done():
                await live_task  # a watcher that already failed did not start
            if on_started is not None and not stop_event.is_set():
                on_started()
            snapshot_taken.set()
            # on_started may itself have requested a stop. Live events keep
            # queueing while startup files convert, so this waits only for
            # queue space, never for a conversion to finish.
            if not stop_event.is_set():
                await self._enqueue_batch(
                    (monotonic(), startup_paths, startup_dot_underscore), queue, pending, in_flight, stop_event,
                )
                # Freeze the bounded buffer before draining so sustained live
                # arrivals cannot prevent startup_released from being set.
                draining_buffered.set()
                while buffered_live and not stop_event.is_set():
                    candidate, (received_at, is_dot_underscore) = buffered_live.popitem(last=False)
                    await self._enqueue_batch(
                        (received_at, [candidate], {candidate} if is_dot_underscore else set()),
                        queue,
                        pending,
                        in_flight,
                        stop_event,
                    )
                startup_released.set()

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
                    self._record_fatal(ordinary)
                if fatal is not None:
                    raise fatal from None
        except Exception as exc:  # pragma: no cover - defensive watcher guard
            self._record_fatal(exc)
        finally:
            status.active = False
            await self._shutdown_workers(queue, workers, live_task, cancel=cancelled)
            self._dot_underscore_paths.clear()
            self._snapshot_dot_underscore.clear()

    async def _wait_for_startup_release(self, startup_released: asyncio.Event, stop_event: asyncio.Event) -> None:
        if startup_released.is_set() or stop_event.is_set():
            return
        release_wait = asyncio.create_task(startup_released.wait())
        stop_wait = asyncio.create_task(stop_event.wait())
        try:
            await asyncio.wait({release_wait, stop_wait}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            release_wait.cancel()
            stop_wait.cancel()

    async def _consume_live_events(
        self,
        directory: Path,
        queue: asyncio.Queue[Path | None],
        pending: set[Path],
        in_flight: dict[Path, bool],
        stop_event: asyncio.Event,
        started: asyncio.Event,
        startup_released: asyncio.Event,
        draining_buffered: asyncio.Event,
        buffered: OrderedDict[Path, tuple[float, bool]],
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
                try:
                    resolved = self._key(resolve_path(raw_path))
                except (OSError, RuntimeError, ValueError):
                    continue
                received.append(resolved)
                if raw_path.name.startswith("._"):
                    batch_dot_underscore.add(resolved)
            if startup_released.is_set():
                await self._enqueue_batch(
                    (received_at, received, batch_dot_underscore), queue, pending, in_flight, stop_event,
                )
                continue
            for idx, resolved in enumerate(received):
                if stop_event.is_set():
                    return
                if not startup_released.is_set() and (
                    draining_buffered.is_set()
                    or (resolved not in buffered and len(buffered) >= self._max_pending_paths)
                ):
                    await self._wait_for_startup_release(startup_released, stop_event)
                    if stop_event.is_set():
                        return
                if startup_released.is_set():
                    remaining = received[idx:]
                    await self._enqueue_batch(
                        (received_at, remaining, batch_dot_underscore), queue, pending, in_flight, stop_event,
                    )
                    break
                prev = buffered.get(resolved)
                is_dot = resolved in batch_dot_underscore or (prev is not None and prev[1])
                buffered[resolved] = (received_at, is_dot)

    async def _enqueue_batch(
        self,
        batch: _LiveBatch,
        queue: asyncio.Queue[Path | None],
        pending: set[Path],
        in_flight: dict[Path, bool],
        stop_event: asyncio.Event,
    ) -> None:
        received_at, paths, dot_underscore = batch
        # Judge the whole batch before waiting for queue space.
        for candidate in self._drop_recent_duplicates(paths, received_at):
            if stop_event.is_set():
                return
            if candidate in dot_underscore:
                self._dot_underscore_paths.add(candidate)
            await self._enqueue_candidate(candidate, queue, pending, in_flight)

    async def _enqueue_candidate(
        self,
        candidate: Path,
        queue: asyncio.Queue[Path | None],
        pending: set[Path],
        in_flight: dict[Path, bool],
    ) -> None:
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
        options: ConvertOptions,
        processor: _FileProcessor,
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
                in_flight[candidate] = False
                if self._stop_event is None or self._stop_event.is_set():
                    continue
                submitted = await self._process_candidate(candidate, options, processor)
                if not submitted and in_flight[candidate]:
                    recheck = candidate
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._record_failure(candidate, exc)
                if in_flight.get(candidate) and not self.stop_requested():
                    recheck = candidate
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
        snapshot = await self._wait_for_stable_snapshot(path)
        return None if snapshot is None else snapshot[0]

    async def _wait_for_stable_snapshot(self, path: Path) -> tuple[Path, _FileSignature] | None:
        """Return the resolved path and the signature of the observation that found it stable."""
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
                        return resolve_path(path), signature
                else:
                    previous_signature = signature
                    stable_observations = 1
            except (OSError, RuntimeError, ValueError):
                previous_signature = None
                stable_observations = 0
                await asyncio.sleep(self._stable_poll_interval)
                continue

            await asyncio.sleep(self._stable_poll_interval)

        return None

    async def _process_candidate(
        self,
        candidate: Path,
        options: ConvertOptions,
        processor: _FileProcessor,
    ) -> bool:
        """Check one candidate; return True once it no longer needs a recheck."""
        done, replaced = await self._try_candidate(candidate, options, processor)
        if replaced and not self.stop_requested():
            # Another file took the path after the stability check. Its event may
            # already have been consumed, so give it one check of its own.
            done, _ = await self._try_candidate(candidate, options, processor)
        return done

    async def _try_candidate(
        self,
        candidate: Path,
        options: ConvertOptions,
        processor: _FileProcessor,
    ) -> tuple[bool, bool]:
        """Return whether ``candidate`` is done with, and whether another file replaced it."""
        if self._is_recent_duplicate(candidate):
            return True, False

        snapshot = await self._wait_for_stable_snapshot(candidate)
        if snapshot is None:
            return False, False
        resolved, signature = snapshot
        try:
            stable_path = self._key(resolved)
            if not self._is_selectable(stable_path):
                return True, False
        except (OSError, RuntimeError, ValueError):
            return False, False
        if (
            candidate.name.startswith("._")
            or stable_path.name.startswith("._")
            or candidate in self._dot_underscore_paths
        ):
            try:
                if await asyncio.to_thread(_is_appledouble, stable_path):
                    return True, False
            except FileNotFoundError:
                return True, False
            except (CandidateChangedError, NotRegularFileError):
                return False, False
        if self._is_recent_duplicate(stable_path) or self.stop_requested():
            return True, False

        display_path = self._display_path(stable_path)
        process_admitted = getattr(processor, "process_admitted_file", None)
        try:
            if process_admitted is None:
                outcome = AdmittedOutcome(True, await processor.process_file(display_path, options))
            else:
                outcome = await process_admitted(
                    display_path, options, admitted_signature=signature, verify_source=self._verify_source,
                )
        except Exception:
            self._status.files_detected += 1
            raise
        if not outcome.admitted:
            return not outcome.recheck, outcome.recheck
        self._status.files_detected += 1
        self._status.files_processed += 1
        # A failed file stays eligible, so an event that arrived during the
        # attempt can schedule a retry instead of being dropped.
        if getattr(outcome.result, "success", True):
            self._remember_recent_path(stable_path, signature=signature)
        else:
            return False, False
        # A new version may have arrived while admission was awaiting
        # processing. Let its pending event schedule a fresh stability check.
        current = _file_signature(stable_path)
        return current is None or current == signature, False

    def _is_selectable(self, path: Path) -> bool:
        root = self._active_root()
        return root is not None and root.relative(path) is not None and self._file_filter.allows_resolved_target(path)

    def _verify_source(self, resolved: Path) -> bool:
        """Repeat the selection checks just before a queued source is read."""
        try:
            path = self._key(resolved)
            return self._is_selectable(path) and not self._is_recent_duplicate(path, touch=False)
        except (OSError, RuntimeError, ValueError):
            return False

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
                if dir_filter(Change.added, str((root_path / name).relative_to(directory)))
                and not file_filter.in_output(root_path / name)
            )
            for name in sorted(filenames):
                candidate = root_path / name
                if not file_filter(Change.added, str(candidate)):
                    continue
                try:
                    resolved = self._key(resolve_path(candidate))
                except (OSError, RuntimeError, ValueError):
                    continue
                if name.startswith("._"):
                    dot_underscore.add(resolved)
                startup_paths.append(resolved)

        self._snapshot_dot_underscore = dot_underscore
        return startup_paths

    def _drop_recent_duplicates(self, paths: Iterable[Path], received_at: float) -> list[Path]:
        """Drop paths already processed with the same file signature."""
        self._expire_recent_paths(received_at)
        return [path for path in paths if not self._is_recent_duplicate(path, received_at)]

    def _expire_recent_paths(self, now: float) -> None:
        if self._dedupe_window_seconds is None:
            return
        # Entries are ordered by their latest observation, including renewals.
        while self._recent_paths:
            oldest, _ = next(iter(self._recent_paths.values()))
            if now - oldest < self._dedupe_window_seconds:
                break
            self._recent_paths.popitem(last=False)

    def _is_recent_duplicate(
        self, path: Path, received_at: float | None = None, *, touch: bool = True,
    ) -> bool:
        key = self._key(path)
        entry = self._recent_paths.get(key)
        if entry is None:
            return False
        seen_at, signature = entry
        if signature is None:
            return False
        if self._dedupe_window_seconds is not None:
            now = monotonic() if received_at is None else received_at
            if now - seen_at >= self._dedupe_window_seconds:
                return False
        if _file_signature(path) != signature:
            return False
        if touch and self._dedupe_window_seconds is None:
            # Timed entries stay ordered by age instead, for _expire_recent_paths.
            self._recent_paths.move_to_end(key)
        return True

    def _remember_recent_path(
        self, path: Path, *, signature: _FileSignature | None = None,
    ) -> _FileSignature | None:
        now = monotonic()
        self._expire_recent_paths(now)
        if signature is None:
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
            return _WatchRoot(resolve_path(Path(self._status.path)))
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
            try:
                error_path: str | None = str(resolve_path(path))
            except (OSError, RuntimeError, ValueError):
                error_path = str(path)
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
        error = WatchError(
            path=error_path,
            code=code,
            message=message,
            stage="watch",
        )
        self._status.failed_events += 1
        self._status.last_error = error
        if self._on_error is not None:
            self._on_error(error)
