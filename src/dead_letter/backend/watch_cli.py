"""CLI runner for ``dead-letter watch``."""

from __future__ import annotations

import argparse
import asyncio
import errno
import json
import os
import signal
import stat
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from dead_letter.backend.cli import (
    _discard_stdout,
    _print_json_error,
    _printable_line,
    _stdout_is_missing,
    _stdout_is_pipe,
    _suppress_json_logging,
    _write_stdout,
    _write_text_stdout,
)
from dead_letter.backend.filesystem import (
    canonicalize_existing_prefix,
    check_directory_destination,
    is_link,
    path_exists,
    path_is_dir,
    path_is_within,
    resolve_path,
    resolve_user_path,
)
from dead_letter.core.types import BundleResult, ConvertOptions, ConvertResult

if TYPE_CHECKING:
    from dead_letter.backend.watch import AdmittedOutcome
    from dead_letter.core._pipeline import _Admission

SourceHandling = Literal["copy", "move"]
OutputStream = Literal["stdout", "stderr"]

# Whether every output operation can go through an open directory (POSIX).
_USE_DIR_FD = (
    {os.open, os.mkdir, os.rename, os.rmdir, os.stat, os.unlink} <= os.supports_dir_fd
    and hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
)
_DIR_FLAGS = (
    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
)
# What opening a missing, replaced or symlinked directory without following links reports.
_NOT_A_DIRECTORY_ERRNOS = frozenset(
    code
    for name in ("ENOENT", "ENOTDIR", "ELOOP", "EMLINK", "EFTYPE")
    if (code := getattr(errno, name, None)) is not None
)


class _OutputRootChangedError(OSError):
    """``--output`` is no longer the directory that was approved at startup."""


class _DestinationError(OSError):
    """One message's place below ``--output`` cannot be used."""


@dataclass(slots=True)
class _PinnedOutput:
    """The identity and open handle (where supported) of ``--output`` at startup."""

    path: Path
    canonical: Path
    stat: os.stat_result
    root_fd: int | None = None

    def close(self) -> None:
        if self.root_fd is not None:
            fd = self.root_fd
            self.root_fd = None
            try:
                os.close(fd)
            except OSError:
                pass

    def __del__(self) -> None:
        self.close()


def _pin_output(path: Path) -> _PinnedOutput:
    root_fd: int | None = None
    try:
        if _USE_DIR_FD:
            root_fd = os.open(path, _DIR_FLAGS)
            found = os.fstat(root_fd)
        else:
            found = os.lstat(path)
        if not stat.S_ISDIR(found.st_mode) or is_link(path):
            raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(path))
        return _PinnedOutput(path, canonicalize_existing_prefix(path), found, root_fd=root_fd)
    except BaseException:
        if root_fd is not None:
            os.close(root_fd)
        raise


def _verify_pinned_root(pinned: _PinnedOutput) -> None:
    """Confirm that ``--output`` still names the directory pinned at startup."""
    try:
        if is_link(pinned.path):
            raise _OutputRootChangedError("the --output directory was replaced while watching")
        current = os.lstat(pinned.path)
        unchanged = stat.S_ISDIR(current.st_mode) and current.st_dev == pinned.stat.st_dev
        if unchanged and pinned.stat.st_ino:
            unchanged = os.path.samestat(current, pinned.stat)
        elif unchanged:
            unchanged = current.st_ino == 0 and canonicalize_existing_prefix(pinned.path) == pinned.canonical
        if not unchanged:
            raise _OutputRootChangedError("the --output directory was replaced while watching")
    except _OutputRootChangedError:
        raise
    except OSError as exc:
        if exc.errno in _NOT_A_DIRECTORY_ERRNOS:
            raise _OutputRootChangedError("the --output directory was replaced while watching") from exc
        raise


def _open_pinned_root(pinned: _PinnedOutput) -> int | None:
    """Check that ``--output`` is still the pinned directory; duplicate its handle where dir_fd works."""
    _verify_pinned_root(pinned)
    if _USE_DIR_FD and pinned.root_fd is not None:
        return os.dup(pinned.root_fd)
    return None


def _step_into(name: str, parent_fd: int, *, create: bool) -> int:
    if create:
        try:
            os.mkdir(name, dir_fd=parent_fd)
        except FileExistsError:
            pass
    return os.open(name, _DIR_FLAGS, dir_fd=parent_fd)


def _check_mirrored_path(pinned: _PinnedOutput, parts: tuple[str, ...], *, create: bool) -> None:
    """Create ``parts`` below the pinned root by path, refusing links (no dir_fd support)."""
    current = pinned.path
    for part in parts:
        current /= part
        if create:
            try:
                current.mkdir()
            except FileExistsError:
                pass
        try:
            mode = os.lstat(current).st_mode
        except FileNotFoundError:
            if create:
                raise
            return
        if not stat.S_ISDIR(mode) or is_link(current):
            raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(current))
    _verify_pinned_root(pinned)
    if not path_is_within(resolve_path(current), pinned.path):
        raise ValueError("computed output directory escapes --output")


@contextmanager
def _open_destination(
    pinned: _PinnedOutput, parts: tuple[str, ...] = (), *, create: bool,
) -> Iterator[int | None]:
    """Yield the directory ``parts`` below the pinned root, opened without following links.

    Yields None where the platform cannot create files relative to an open
    directory; the path was then checked component by component. Raises
    _OutputRootChangedError when the root was replaced and _DestinationError
    when only this destination is unusable.
    """
    current: int | None = None
    try:
        try:
            current = _open_pinned_root(pinned)
            if current is None:
                _check_mirrored_path(pinned, parts, create=create)
            else:
                for part in parts:
                    try:
                        child = _step_into(part, current, create=create)
                    except FileNotFoundError:
                        if create:
                            raise
                        break  # A dry run creates nothing.
                    os.close(current)
                    current = child
        except _OutputRootChangedError:
            raise
        except (OSError, ValueError) as exc:
            raise _DestinationError(f"cannot use the output directory: {exc}") from exc
        yield current
    finally:
        if current is not None:
            os.close(current)


def _emit_error(
    *,
    json_output: bool,
    code: str,
    message: str,
    hint: str,
    name: str = "watch",
) -> int:
    try:
        if json_output:
            _print_json_error(code, hint, stage="watch")
        else:
            clean_name = _printable_line(name, stream=sys.stderr)
            clean_message = _printable_line(message, stream=sys.stderr)
            print(f"{clean_name}: {code}: {clean_message}", file=sys.stderr, flush=True)
    except OSError:
        _discard_stderr()
    return 1


def _discard_stderr() -> None:
    """Send what a broken stderr still buffers to the null device, so exit keeps its status."""
    if sys.stderr is None or sys.stderr is not sys.__stderr__:
        return
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull, sys.stderr.fileno())
        finally:
            os.close(devnull)
    except (AttributeError, OSError, ValueError):
        pass


def _write_json_event(payload: dict[str, Any]) -> None:
    """Write one NDJSON event: a single ASCII line, flushed at once."""
    _write_stdout(json.dumps({"schema_version": 1, **payload}, ensure_ascii=True, allow_nan=False, sort_keys=True) + "\n")


def _write_text_event(line: str, *, err: bool = False) -> None:
    stream = sys.stderr if err else sys.stdout
    clean = _printable_line(line, stream=stream)
    if err:
        print(clean, file=sys.stderr, flush=True)
    else:
        _write_text_stdout(clean + "\n")


def _is_closed_pipe(exc: OSError) -> bool:
    """Whether ``exc`` indicates the stdout reader closed the pipe early."""
    return isinstance(exc, BrokenPipeError) or (
        sys.platform == "win32" and exc.errno == errno.EINVAL and _stdout_is_pipe()
    )


def _stdout_failure(exc: OSError, *, json_output: bool, watcher_failed: bool) -> int:
    """Return the exit code for a failed stdout write; a reader that left is a clean end."""
    # Check the fd before _discard_stdout() replaces it with /dev/null.
    closed_pipe = _is_closed_pipe(exc)
    _discard_stdout()
    if closed_pipe:
        return 1 if watcher_failed else 0
    return _emit_error(
        json_output=json_output,
        code="watch_stdout_write_failed",
        message=f"cannot write to stdout: {exc.strerror or exc}",
        hint="Could not write watch events to stdout.",
    )


def _relative_source(path: Path, input_root: Path) -> str:
    try:
        return path.relative_to(input_root).as_posix()
    except ValueError:
        try:
            return resolve_path(path).relative_to(resolve_path(input_root)).as_posix()
        except (OSError, RuntimeError, ValueError):
            return path.name


def _flat_destination_dir(source: Path, input_root: Path, output_root: Path) -> Path:
    rel = Path(_relative_source(source, input_root))
    dest = output_root / rel.parent if rel.parent != Path(".") else output_root
    resolved_dest = resolve_path(dest)
    if not path_is_within(resolved_dest, output_root):
        raise ValueError("computed output directory escapes --output")
    return dest


def _convert_flat(
    source: Path,
    *,
    input_root: Path,
    output_root: Path,
    options: ConvertOptions,
) -> ConvertResult:
    from dead_letter.core._pipeline import convert

    dest_dir = _flat_destination_dir(source, input_root, output_root)
    if not options.dry_run:
        dest_dir.mkdir(parents=True, exist_ok=True)
    return convert(source, output=dest_dir, options=options)


def _convert_bundle(
    source: Path,
    *,
    output_root: Path,
    options: ConvertOptions,
    source_handling: SourceHandling,
) -> BundleResult:
    from dead_letter.core._pipeline import convert_to_bundle

    if not options.dry_run:
        output_root.mkdir(parents=True, exist_ok=True)
    return convert_to_bundle(
        source,
        bundle_root=output_root,
        options=options,
        source_handling=source_handling,
    )


def _convert_admitted(
    source: Path,
    *,
    admission: _Admission,
    input_root: Path,
    output_root: Path,
    pinned: _PinnedOutput | None,
    options: ConvertOptions,
    bundle: bool,
    source_handling: SourceHandling,
) -> ConvertResult | BundleResult:
    """Convert only the admitted version of ``source``, only below the pinned output root."""
    from dead_letter.core._pipeline import (
        _CommitAborted,
        _convert,
        _convert_to_bundle_with_diagnostics,
        _failed_result,
    )

    if pinned is None and not options.dry_run:
        raise RuntimeError("watch output directory is not pinned")
    parts = () if bundle else Path(_relative_source(source, input_root)).parent.parts
    root_changed: list[_OutputRootChangedError] = []

    def before_commit() -> None:
        if pinned is None:
            return
        try:
            _verify_pinned_root(pinned)
        except _OutputRootChangedError as exc:
            root_changed.append(exc)
            raise _CommitAborted() from exc

    def convert(directory_fd: int | None) -> ConvertResult | BundleResult:
        try:
            if bundle:
                result, _diagnostics = _convert_to_bundle_with_diagnostics(
                    source,
                    bundle_root=output_root,
                    options=options,
                    source_handling=source_handling,
                    admission=admission,
                    bundle_root_fd=directory_fd,
                    before_commit=before_commit if pinned is not None else None,
                    classify_output_errors=True,
                )
                return result
            # The trailing separator keeps a directory named like ``x.md`` a directory.
            return _convert(
                source,
                output=f"{output_root.joinpath(*parts)}{os.sep}",
                options=options,
                admission=admission,
                output_dir_fd=directory_fd,
                before_commit=before_commit if pinned is not None else None,
                classify_output_errors=True,
            )
        except _CommitAborted:
            assert root_changed
            raise root_changed[0] from None

    if pinned is None:
        return convert(None)
    try:
        with _open_destination(pinned, parts, create=not options.dry_run) as directory_fd:
            return convert(directory_fd)
    except _DestinationError as exc:
        failure = _failed_result(source, options, exc)
        failure.error_code = "output_unusable"
        return failure


class _CliWatchProcessor:
    """Serialize conversions per watch session and emit CLI/NDJSON events."""

    def __init__(
        self,
        *,
        input_root: Path,
        output_root: Path,
        bundle: bool,
        source_handling: SourceHandling,
        json_output: bool,
        pinned_output: _PinnedOutput | None = None,
        on_io_error: Any = None,
        on_fatal: Callable[[Exception], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> None:
        self._input_root = input_root
        self._output_root = output_root
        self._bundle = bundle
        self._source_handling: SourceHandling = source_handling
        self._json_output = json_output
        self._pinned_output = pinned_output
        self._on_io_error = on_io_error
        self._on_fatal = on_fatal
        self._should_stop = should_stop or (lambda: False)
        self._lock = asyncio.Lock()
        self.converted = 0
        self.skipped = 0
        self.errors = 0

    def _emit_line(self, *, json_payload: dict[str, Any] | None = None, text: str = "", err: bool = False) -> None:
        try:
            if json_payload is not None:
                _write_json_event(json_payload)
            else:
                _write_text_event(text, err=err)
        except OSError as exc:
            if self._on_io_error is not None:
                self._on_io_error(exc, stream="stderr" if err else "stdout")
            else:
                raise

    async def process_file(self, path: Path, options: ConvertOptions) -> object:
        """Convert ``path`` as it is now, without a stability check to hold it to."""
        async with self._lock:
            if self._should_stop():
                return None
            if self._bundle:
                result: ConvertResult | BundleResult = await asyncio.to_thread(
                    _convert_bundle,
                    path,
                    output_root=self._output_root,
                    options=options,
                    source_handling=self._source_handling,
                )
            else:
                result = await asyncio.to_thread(
                    _convert_flat,
                    path,
                    input_root=self._input_root,
                    output_root=self._output_root,
                    options=options,
                )
            self._report(_relative_source(path, self._input_root), result, options)
            return result

    async def process_admitted_file(
        self,
        path: Path,
        options: ConvertOptions,
        *,
        admitted_signature: tuple[int, int, int, int],
        verify_source: Callable[[Path], bool],
    ) -> AdmittedOutcome:
        """Convert the version of ``path`` that was found stable, or nothing.

        The path can change while other conversions hold the lock, so it is
        checked again here and once more on the opened descriptor.
        """
        from dead_letter.backend.watch import AdmittedOutcome
        from dead_letter.core._pipeline import _Admission, _matches_admission

        admission = _Admission(
            source_dir=self._input_root,
            listed=path,
            identity=admitted_signature[:2],
            signature=admitted_signature,
            verify_resolved=verify_source,
        )

        def current_source() -> os.stat_result | None:
            """The regular file now at ``path``, if it may still be watched."""
            try:
                resolved = resolve_path(path)
                found = os.stat(resolved)
            except (OSError, RuntimeError, ValueError):
                return None
            return found if stat.S_ISREG(found.st_mode) and verify_source(resolved) else None

        async with self._lock:
            if self._should_stop():
                return AdmittedOutcome(admitted=False)
            found = current_source()
            if found is None:
                return AdmittedOutcome(admitted=False)
            if not _matches_admission(found, admission):
                return AdmittedOutcome(admitted=False, recheck=True)
            try:
                result = await asyncio.to_thread(
                    _convert_admitted,
                    path,
                    admission=admission,
                    input_root=self._input_root,
                    output_root=self._output_root,
                    pinned=self._pinned_output,
                    options=options,
                    bundle=self._bundle,
                    source_handling=self._source_handling,
                )
            except _OutputRootChangedError as exc:
                if self._on_fatal is None:
                    raise
                self._on_fatal(exc)
                return AdmittedOutcome(admitted=False)
            if result.error_code == "source_changed":
                return AdmittedOutcome(admitted=False, recheck=current_source() is not None)
            self._report(_relative_source(path, self._input_root), result, options)
            return AdmittedOutcome(admitted=True, result=result)

    def _report(self, source_rel: str, result: ConvertResult | BundleResult, options: ConvertOptions) -> None:
        if result.success:
            if options.dry_run:
                self.skipped += 1
                output_path: str | None = None
                bundle_path: str | None = None
            else:
                self.converted += 1
                if isinstance(result, BundleResult):
                    output_path = None if result.markdown is None else str(result.markdown)
                    bundle_path = None if result.bundle is None else str(result.bundle)
                else:
                    output_path = None if result.output is None else str(result.output)
                    bundle_path = None
            if self._json_output:
                self._emit_line(json_payload={
                    "event": "converted",
                    "source": source_rel,
                    "output": output_path,
                    "bundle": bundle_path,
                    "success": True,
                    "dry_run": options.dry_run,
                })
            else:
                target = bundle_path or output_path or "(dry-run)"
                verb = "dry-run" if options.dry_run else "converted"
                self._emit_line(text=f"{verb}: {source_rel} -> {target}")
        else:
            self.errors += 1
            error_code = result.error_code or "conversion_error"
            error_message = result.error or "unknown conversion error"
            if self._json_output:
                self._emit_line(json_payload={
                    "event": "failed",
                    "source": source_rel,
                    "output": None,
                    "bundle": None,
                    "success": False,
                    "dry_run": options.dry_run,
                    "error_code": error_code,
                })
            else:
                self._emit_line(text=f"{source_rel}: {error_code}: {error_message}", err=True)


def validate_watch_args(args: argparse.Namespace) -> str | None:
    """Return a plain-text argument error for contradictory watch flags, or None."""
    if args.bundle and args.delete_eml:
        return "--delete-eml cannot be used with --bundle; use --source-handling move instead"
    if not args.bundle and args.source_handling is not None:
        return "--source-handling requires --bundle"
    return None


async def _run_watch_session(
    *,
    input_dir: Path,
    output_dir: Path,
    pinned_output: _PinnedOutput | None,
    options: ConvertOptions,
    bundle: bool,
    source_handling: SourceHandling,
    include_existing: bool,
    json_output: bool,
    preset: str | None,
) -> int:
    from dead_letter.backend.watch import WatchError, WatchManager

    stop_signal: list[int] = []
    io_error: list[tuple[OSError, OutputStream]] = []
    started = False
    loop = asyncio.get_running_loop()
    watcher_errors = 0

    def on_io_error(exc: OSError, *, stream: OutputStream = "stdout") -> None:
        if not io_error:
            io_error.append((exc, stream))
            manager.request_stop()

    processor = _CliWatchProcessor(
        input_root=input_dir,
        output_root=output_dir,
        bundle=bundle,
        source_handling=source_handling,
        json_output=json_output,
        pinned_output=pinned_output,
        on_io_error=on_io_error,
        on_fatal=lambda exc: manager.fail_session(exc),
        should_stop=lambda: bool(
            stop_signal or io_error or manager.stop_requested() or manager.status().watcher_failed
        ),
    )

    def on_error(error: WatchError) -> None:
        nonlocal watcher_errors
        watcher_errors += 1
        try:
            if json_output:
                _write_json_event({"event": "watch_error", "error_code": error.code})
            else:
                _write_text_event(f"watch: {error.code}: {error.message}", err=True)
        except OSError as exc:
            on_io_error(exc, stream="stdout" if json_output else "stderr")

    def emit_started() -> None:
        nonlocal started
        started = True
        try:
            if json_output:
                _write_json_event({
                    "event": "started",
                    "input_path": str(input_dir),
                    "output_root": str(output_dir),
                    "bundle": bundle,
                    "source_handling": source_handling if bundle else None,
                    "dry_run": options.dry_run,
                    "preset": preset,
                    "include_existing": include_existing,
                })
            else:
                mode_label = f"bundle ({source_handling})" if bundle else "flat"
                _write_text_event(f"watching {input_dir} -> {output_dir} ({mode_label})")
        except OSError as exc:
            on_io_error(exc)

    manager = WatchManager(dedupe_window_seconds=None, on_error=on_error)

    def handle_signal(signum: int, _frame: object = None) -> None:
        if not stop_signal:
            stop_signal.append(signum)
            loop.call_soon_threadsafe(manager.request_stop)

    installed: dict[int, Any] = {}
    if threading.current_thread() is threading.main_thread():
        candidate_signals: list[int] = [signal.SIGINT]
        if os.name == "posix":
            for sig_name in ("SIGTERM", "SIGHUP"):
                sig = getattr(signal, sig_name, None)
                if sig is not None:
                    candidate_signals.append(sig)
        for signum in candidate_signals:
            current = signal.getsignal(signum)
            if signum == signal.SIGINT or current is signal.SIG_DFL:
                installed[signum] = current
                signal.signal(signum, handle_signal)

    try:
        await manager.start(
            input_dir,
            options,
            processor,
            output_root=output_dir,
            include_existing=include_existing,
            on_started=emit_started,
        )
        if stop_signal:
            manager.request_stop()
        status = manager.status()
        if not started and (status.watcher_failed or not (status.active or stop_signal)):
            await manager.stop()
            last = manager.status().last_error
            if last is not None and watcher_errors == 0:
                on_error(last)
            if io_error:
                _discard_stdout() if io_error[0][1] == "stdout" else _discard_stderr()
            return 1

        if not started:
            emit_started()  # a signal arrived first, so nothing was submitted

        await manager.wait()
    except KeyboardInterrupt:
        if not stop_signal:
            stop_signal.append(signal.SIGINT)
    finally:
        for signum, previous in installed.items():
            signal.signal(signum, previous)
        await manager.stop()

    status = manager.status()
    if io_error:
        exc, stream = io_error[0]
        if stream == "stdout":
            return _stdout_failure(exc, json_output=json_output, watcher_failed=status.watcher_failed)
        return _emit_error(
            json_output=json_output,
            code="watch_failed",
            message=f"cannot write to stderr: {exc.strerror or exc}",
            hint="Could not write watch errors to stderr.",
        )

    stopped_by_signal = bool(stop_signal)
    try:
        if json_output:
            _write_json_event({
                "event": "stopped",
                "files_detected": status.files_detected,
                "converted": processor.converted,
                "skipped": processor.skipped,
                "errors": processor.errors + status.failed_events,
            })
        else:
            _write_text_event(
                f"stopped: {processor.converted} converted, {processor.skipped} skipped, "
                f"{processor.errors + status.failed_events} errors"
            )
    except OSError as exc:
        return _stdout_failure(exc, json_output=json_output, watcher_failed=status.watcher_failed)

    if status.watcher_failed:
        return 1
    if not stopped_by_signal:
        return 1 if status.failed_events else 0
    if stop_signal[0] == signal.SIGINT:
        return 130
    return 0


def run_watch(args: argparse.Namespace, *, options: ConvertOptions) -> int:
    """Validate arguments and run the watch loop."""
    if contradiction := validate_watch_args(args):
        print(f"watch: {contradiction}", file=sys.stderr, flush=True)
        return 2

    if args.json and _stdout_is_missing():
        return _emit_error(
            json_output=True,
            code="watch_stdout_unavailable",
            message="stdout is unavailable",
            hint="Could not write watch events to stdout.",
        )

    try:
        import watchfiles as _watchfiles  # noqa: F401
    except ModuleNotFoundError as exc:
        if exc.name == "watchfiles":
            return _emit_error(
                json_output=args.json,
                code="watch_dependency_missing",
                message="dead-letter watch requires watchfiles; install with: pip install 'dead-letter[cli]'",
                hint="Install watch support with: pip install 'dead-letter[cli]'.",
            )
        return _emit_error(
            json_output=args.json,
            code="watch_dependency_missing",
            message=f"watchfiles failed to import: missing {exc.name}",
            hint="Reinstall watch support with: pip install 'dead-letter[cli]'.",
        )
    except ImportError as exc:
        return _emit_error(
            json_output=args.json,
            code="watch_dependency_missing",
            message=f"watchfiles failed to import: {exc}",
            hint="Reinstall watch support with: pip install 'dead-letter[cli]'.",
        )

    label = "input directory"
    try:
        input_dir = resolve_user_path(args.input_dir, label=label)
        label = "--output"
        output_dir = resolve_user_path(args.output, label=label)
    except ValueError as exc:
        return _emit_error(
            json_output=args.json,
            code="invalid_path",
            message=str(exc),
            hint=f"Check {label}; if it starts with ~ or ~user, write the full path instead.",
        )

    try:
        if not path_exists(input_dir):
            return _emit_error(
                json_output=args.json,
                code="input_unusable",
                message=f"watched directory does not exist: {args.input_dir}",
                hint="Pass an existing readable directory to watch.",
            )
        if not path_is_dir(input_dir):
            return _emit_error(
                json_output=args.json,
                code="input_unusable",
                message=f"watched path is not a directory: {args.input_dir}",
                hint="Pass an existing readable directory to watch.",
            )
    except OSError as exc:
        return _emit_error(
            json_output=args.json,
            code="input_unusable",
            message=f"cannot inspect watched directory: {exc.strerror or exc}",
            hint="Pass an existing readable directory to watch.",
        )

    try:
        check_directory_destination(output_dir)
    except OSError as exc:
        return _emit_error(
            json_output=args.json,
            code="output_unusable",
            message=f"--output cannot be used as a directory: {exc.strerror or exc}",
            hint="Choose an --output directory that exists or can be created.",
        )

    # The two may be spelled differently and still name overlapping directories.
    canonical_input = canonicalize_existing_prefix(input_dir)
    if path_is_within(canonical_input, canonicalize_existing_prefix(output_dir)):
        return _emit_error(
            json_output=args.json,
            code="output_overlap",
            message="--output cannot be the watched directory or an ancestor of it",
            hint="Choose an --output directory separate from (or nested inside) the watched directory.",
        )

    effective_options = replace(
        options,
        # Kept for a dry run, which deletes nothing: core uses it to preview the
        # inline images that a deleting run embeds.
        delete_eml=bool(args.delete_eml and not args.bundle),
        dry_run=bool(args.dry_run),
        report=False,
    )
    if not effective_options.dry_run:
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return _emit_error(
                json_output=args.json,
                code="output_unusable",
                message=f"--output cannot be used as a directory: {exc.strerror or exc}",
                hint="Choose an --output directory that exists or can be created.",
            )
        if path_is_within(canonical_input, canonicalize_existing_prefix(output_dir)):
            return _emit_error(
                json_output=args.json,
                code="output_overlap",
                message="--output cannot be the watched directory or an ancestor of it",
                hint="Choose an --output directory separate from (or nested inside) the watched directory.",
            )

    pinned_output: _PinnedOutput | None = None
    try:
        # A dry run does not create a missing directory, so it has none to pin.
        if not effective_options.dry_run or path_exists(output_dir):
            pinned_output = _pin_output(output_dir)
    except OSError as exc:
        return _emit_error(
            json_output=args.json,
            code="output_unusable",
            message=f"--output cannot be used as a directory: {exc.strerror or exc}",
            hint="Choose an --output directory that exists or can be created.",
        )

    source_handling: SourceHandling = args.source_handling or "copy"

    try:
        if args.json:
            with _suppress_json_logging():
                return asyncio.run(
                    _run_watch_session(
                        input_dir=input_dir,
                        output_dir=output_dir,
                        pinned_output=pinned_output,
                        options=effective_options,
                        bundle=bool(args.bundle),
                        source_handling=source_handling,
                        include_existing=not bool(args.no_existing),
                        json_output=True,
                        preset=args.preset,
                    )
                )
        return asyncio.run(
            _run_watch_session(
                input_dir=input_dir,
                output_dir=output_dir,
                pinned_output=pinned_output,
                options=effective_options,
                bundle=bool(args.bundle),
                source_handling=source_handling,
                include_existing=not bool(args.no_existing),
                json_output=False,
                preset=args.preset,
            )
        )
    except KeyboardInterrupt:
        return 130
    except OSError as exc:
        _discard_stdout()
        return _emit_error(
            json_output=args.json,
            code="watch_failed",
            message=f"watch I/O error: {exc.strerror or exc}",
            hint="Run again without --json to see the details.",
        )
    except Exception:
        if not args.json:
            raise
        return _emit_error(
            json_output=True,
            code="watch_failed",
            message="",
            hint="Run again without --json to see the details.",
        )
    finally:
        if pinned_output is not None:
            pinned_output.close()
