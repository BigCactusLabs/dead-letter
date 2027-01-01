"""CLI batch loop for MBOX. Keep results and report entries off the heap."""

from __future__ import annotations

import functools
import json
import os
import signal
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal, ParamSpec

from dead_letter.backend._report_publish import (
    RECOVERY_INDEX as _RECOVERY_INDEX,
    RECOVERY_STATUSES as _RECOVERY_STATUSES,
    publish_collision_safe_report,
)
from dead_letter.backend.cli import _APPLE_MAIL_HINTS, _format_json, _print_json_error, _printable_line, _suppress_json_logging
from dead_letter.backend.filesystem import resolve_path
from dead_letter.core.apple_mail import AppleMailMboxError, SourceReplacedError, StoreOutput, package_output
from dead_letter.core.mbox import MboxLimits, UnescapeMode
from dead_letter.core.mbox_import import _convert_mbox, convert_mbox
from dead_letter.core.mbox_archive import _convert_mbox_archive
from dead_letter.core.mbox_isolation import MboxBudgetError, resolve_workers
from dead_letter.core.stream_report import StreamingReport
from dead_letter.core.types import ConvertOptions

if TYPE_CHECKING:
    from dead_letter.core.apple_mail import AppleMailMboxClassification

P = ParamSpec("P")

# An archive can hold any number of failures; --json lists only the first ones.
CLI_MAX_MBOX_JSON_FAILURES = 20
# Main-thread flag used only while writing the single terminal JSON result so a
# POSIX termination signal records itself for re-delivery without splitting the write.
_DEFER_TERMINATION_SIGNAL = False


def _finish_report(
    report: StreamingReport, root: Path, *, resume: bool, pinned_output: StoreOutput | None = None, **kwargs,
) -> Path:
    if pinned_output is not None:
        return report.finish(root, pinned_output=pinned_output, collision_safe=resume, **kwargs)
    if not resume:
        return report.finish(root, **kwargs)
    return publish_collision_safe_report(report, root, **kwargs)


@contextmanager
def _termination_as_interrupt() -> Iterator[list[int]]:
    """Route SIGTERM/SIGHUP through the Ctrl-C cleanup path (POSIX main thread).

    Python's default action for these signals ends the process without running
    cleanup, which would leave a timed worker and temporary directories behind.
    Only a signal still at that default is routed: an ignored one (nohup) stays
    ignored and a caller's handler stays installed. The first routed signal
    raises KeyboardInterrupt; a repeat during cleanup takes the default action.
    The received signal numbers are yielded to the caller.
    """
    received: list[int] = []
    if os.name != "posix" or threading.current_thread() is not threading.main_thread():
        yield received
        return

    def interrupt(signum: int, _frame: object) -> None:
        if received:
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)
            return
        received.append(signum)
        if _DEFER_TERMINATION_SIGNAL:
            return
        raise KeyboardInterrupt

    signals = [getattr(signal, name, None) for name in ("SIGTERM", "SIGHUP")]
    previous = {
        signum: signal.signal(signum, interrupt) for signum in signals
        if signum is not None and signal.getsignal(signum) is signal.SIG_DFL
    }
    try:
        yield received
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _terminate_after_cleanup(run: Callable[P, int]) -> Callable[P, int]:
    """Make SIGTERM/SIGHUP clean up like Ctrl-C, then end with that signal (POSIX).

    After the cleanup (interrupted report included), the signal is raised again
    with its default action, so the process ends with the conventional status
    for that signal rather than exit code 130.
    """
    @functools.wraps(run)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> int:
        received: list[int] = []
        try:
            with _termination_as_interrupt() as received:
                try:
                    return run(*args, **kwargs)
                except KeyboardInterrupt:
                    if not received:
                        raise
                    return 130
        finally:
            # Also after a failed write: a supervisor may have closed stderr.
            if received:
                for stream in (sys.stdout, sys.stderr):
                    try:
                        if stream is not None:
                            stream.flush()
                    except (OSError, ValueError):
                        pass
                signal.signal(received[0], signal.SIG_DFL)
                os.kill(os.getpid(), received[0])
    return wrapper


@_terminate_after_cleanup
def run_mbox(
    source: str | Path,
    *,
    output: str | None,
    options: ConvertOptions,
    max_message_mib: int = 64,
    unescape: UnescapeMode = "preserve",
    bundles: bool = False,
    timeout_seconds: float | None = None,
    memory_limit_mib: int | None = None,
    cpu_seconds: int | None = None,
    max_output_mib: int | None = None,
    workers: int | Literal["auto"] = 1,
    archive_input: bool = False,
    member: str | None = None,
    staging_dir: str | None = None,
    resume: bool = False,
    json_output: bool = False,
    preset: str | None = None,
    apple_mail_package: AppleMailMboxClassification | None = None,
) -> int:
    """Run one import. ``apple_mail_package`` is the export package the caller admitted."""
    if resume and (archive_input or options.dry_run):
        if json_output:
            _print_json_error(
                "mbox_resume_unsupported",
                "Remove --mbox-resume, or use it with a flat .mbox file and without --dry-run.",
            )
        else:
            print("MBOX resume does not support dry runs or compressed input", file=sys.stderr)
        return 1
    if output is not None:
        root = resolve_path(Path(output).expanduser())
    elif apple_mail_package is not None:
        root = resolve_path(apple_mail_package.default_output)
    else:
        root = resolve_path(resolve_path(Path(source).expanduser()).with_suffix(".markdown"))
    package_root = (
        apple_mail_package.package_root if apple_mail_package is not None
        else resolve_path(Path(source).expanduser())
    )
    pinned_output: StoreOutput | None = None
    if apple_mail_package is not None or (not archive_input and os.path.isdir(package_root)):
        # Before the report and interrupt handling below, which writes to root.
        try:
            pinned_output = package_output(
                package_root, root,
                expected_identity=None if apple_mail_package is None else apple_mail_package.root_identity,
            )
            root = pinned_output.root
        except (AppleMailMboxError, OSError) as exc:
            if not json_output:
                print(f"MBOX import failed: {_printable_line(str(exc), stream=sys.stderr)}", file=sys.stderr)
            elif isinstance(exc, AppleMailMboxError):
                _print_json_error(exc.code, _APPLE_MAIL_HINTS[exc.code])
            elif isinstance(exc, SourceReplacedError):
                _print_json_error(
                    "input_unusable", "Make the .mbox directory and everything in it readable, or pass a copy of it.",
                )
            else:
                _print_json_error(
                    "mbox_import_failed",
                    "Check --output and the MBOX limits; run again without --json to see the details.",
                )
            return 1
    started = monotonic()
    # Single immutable state tuple committed in one assignment per record so an
    # async KeyboardInterrupt never splits counts, samples, and recovery totals:
    # (written, skipped, failures, fatal, failure_samples, recovery_counts).
    state: tuple[int, int, int, bool, tuple[dict[str, Any], ...], tuple[int, int, int, int]] = (
        0, 0, 0, False, (), (0, 0, 0, 0),
    )
    interrupted = False
    report_path: Path | None = None
    report_failed = False
    report_error_message: str | None = None
    report_interrupted = False
    archive_summary = {} if archive_input else None
    max_message_bytes = max_message_mib * 1024 * 1024
    max_line_bytes = 1024 * 1024
    worker_count = 1

    def recovery_dict(counts: tuple[int, int, int, int]) -> dict[str, int]:
        return dict(zip(_RECOVERY_STATUSES, counts, strict=True))

    def envelope() -> dict[str, Any]:
        written, skipped, failures, fatal, failure_samples, recovery_counts = state
        processed = written + skipped + failures
        if interrupted:
            status = "interrupted"
        elif fatal or (failures and failures == processed):
            status = "failed"
        else:
            status = "completed_with_errors" if failures else "succeeded"
        return {
            "schema_version": 1,
            "mode": "archive" if archive_input else "mbox",
            "status": status,
            "archive_fatal": fatal,
            "dry_run": options.dry_run,
            "bundles": bundles,
            "resume": resume,
            "preset": preset,
            "input_path": str(resolve_path(Path(source).expanduser())),
            "output_root": str(root),
            "report_path": None if report_path is None else str(report_path),
            "duration_ms": int((monotonic() - started) * 1000),
            "summary": {"processed": processed, "written": written, "skipped": skipped, "errors": failures},
            "failures": list(failure_samples),
            "omitted_failures": max(0, failures - len(failure_samples)),
            "recovery_counts": recovery_dict(recovery_counts) if resume else None,
        }

    def keep_interrupt(exc_type: type[BaseException] | None, *_: object) -> bool:
        # An interrupt outside the import loop (setup, report, cleanup) must
        # still end in the envelope instead of leaving this function.
        nonlocal interrupted
        if not json_output or exc_type is None or not issubclass(exc_type, KeyboardInterrupt):
            return False
        interrupted = True
        return True

    with ExitStack() as stack:
        if pinned_output is not None:
            stack.enter_context(pinned_output)
        if json_output:
            stack.enter_context(_suppress_json_logging())
        stack.push(keep_interrupt)
        report: StreamingReport | None = None
        if options.report:
            report = StreamingReport()
            report.__enter__()

            def close_report(exc_type: type[BaseException] | None, exc: BaseException | None, tb: Any) -> bool:
                nonlocal report_failed, report_error_message
                try:
                    report.__exit__(exc_type, exc, tb)
                except OSError as close_exc:
                    if not report_failed:
                        report_failed = True
                        report_error_message = (
                            json.dumps(str(close_exc), ensure_ascii=True) if archive_input else str(close_exc)
                        )
                return False

            stack.push(close_report)
        try:
            limits = MboxLimits(max_message_bytes=max_message_bytes)
            max_line_bytes = limits.max_line_bytes
            worker_count = resolve_workers(workers, worker_mode=timeout_seconds is not None)
            convert = _convert_mbox_archive if archive_input else convert_mbox
            archive_options: dict[str, Any] = dict(member=member, staging_dir=staging_dir, archive_summary=archive_summary) if archive_input else {}
            import_path = source
            if apple_mail_package is not None and apple_mail_package.inner_mbox is not None:
                # Classified once: every open must find the file admitted then.
                convert, import_path = _convert_mbox, apple_mail_package.inner_mbox
                archive_options.update(
                    _label=apple_mail_package.label, _default_root=apple_mail_package.default_output,
                    _package="apple_mail", _expected_signature=apple_mail_package.inner_signature,
                    _package_root=apple_mail_package.package_root, _allow_apple_mail_package=False,
                    _root_identity=apple_mail_package.root_identity, _pinned_output=pinned_output,
                )
            if resume:
                archive_options["resume"] = True
            # Finish importer cleanup (and release the resume lock) before the
            # report claims success, including when Ctrl-C closes the iterator.
            with closing(convert(
                import_path, output=root, options=options, limits=limits,
                unescape=unescape, bundles=bundles, timeout_seconds=timeout_seconds,
                memory_limit_mib=memory_limit_mib, cpu_seconds=cpu_seconds, max_output_mib=max_output_mib,
                workers=worker_count, **archive_options,
            )) as results:
                for item in results:
                    entry: dict[str, Any] = {"source": item.source, "output": None, "success": item.success}
                    if item.output is not None:
                        entry["output"] = item.output.relative_to(root).as_posix()
                    if item.mbox is not None:
                        entry["mbox"] = item.mbox
                    if item.diagnostics is not None:
                        entry["diagnostics"] = item.diagnostics
                    recovery = getattr(item, "recovery", None)
                    if recovery is not None:
                        entry["recovery"] = recovery
                    if item.error is not None:
                        entry["error"] = item.error

                    written, skipped, failures, fatal, failure_samples, recovery_counts = state
                    next_fatal = fatal or item.mbox is None
                    if not item.success:
                        next_written, next_skipped, next_failures = written, skipped, failures + 1
                        if len(failure_samples) < CLI_MAX_MBOX_JSON_FAILURES:
                            next_samples = (
                                *failure_samples,
                                {
                                    "index": item.mbox["index"] if item.mbox is not None else None,
                                    "error_code": (item.error or {}).get("code") or "conversion_error",
                                },
                            )
                        else:
                            next_samples = failure_samples
                    elif item.output is None:
                        next_written, next_skipped, next_failures, next_samples = (
                            written, skipped + 1, failures, failure_samples,
                        )
                    else:
                        next_written, next_skipped, next_failures, next_samples = (
                            written + 1, skipped, failures, failure_samples,
                        )
                    if recovery is not None:
                        slot = _RECOVERY_INDEX[recovery["status"]]
                        next_recovery_list: list[int] = list(recovery_counts)
                        next_recovery_list[slot] += 1
                        next_recovery = (
                            next_recovery_list[0],
                            next_recovery_list[1],
                            next_recovery_list[2],
                            next_recovery_list[3],
                        )
                    else:
                        next_recovery = recovery_counts
                    state = (next_written, next_skipped, next_failures, next_fatal, next_samples, next_recovery)

                    if item.error is not None and not json_output:
                        label = (
                            json.dumps(item.source, ensure_ascii=True)
                            if archive_input
                            else _printable_line(item.source, stream=sys.stderr)
                        )
                        code = _printable_line(str(item.error["code"]), stream=sys.stderr)
                        message = _printable_line(str(item.error["message"]), stream=sys.stderr)
                        print(f"{label}: {code}: {message}", file=sys.stderr)
                    if report is not None:
                        report.append(entry)
        except KeyboardInterrupt:
            interrupted = True
        except (OSError, ValueError, RuntimeError) as exc:
            # RuntimeError: the archive importer re-raises an archive parser
            # failure it does not recognize.
            if json_output and isinstance(exc, AppleMailMboxError):
                _print_json_error(exc.code, _APPLE_MAIL_HINTS[exc.code])
                return 1
            if json_output:
                _print_json_error(
                    exc.code if isinstance(exc, MboxBudgetError) else "mbox_import_failed",
                    "Check --output and the MBOX limits; run again without --json to see the details.",
                )
                return 1
            message = (
                json.dumps(str(exc), ensure_ascii=True)
                if archive_input
                else _printable_line(str(exc), stream=sys.stderr)
            )
            print(f"MBOX import failed: {message}", file=sys.stderr)
            return 1
        if report is not None:
            try:
                import_options = {"unescape": unescape, "bundles": bundles,
                                  "max_message_bytes": max_message_bytes,
                                  "max_line_bytes": max_line_bytes,
                                  "timeout_seconds": timeout_seconds,
                                  "memory_limit_mib": memory_limit_mib,
                                  "cpu_seconds": cpu_seconds,
                                  "max_output_mib": max_output_mib,
                                  "workers": worker_count if timeout_seconds is not None else None}
                if resume:
                    import_options.update(resume=True, recovery_counts=recovery_dict(state[5]))
                pinned_options: dict[str, Any] = {} if pinned_output is None else {"pinned_output": pinned_output}
                report_path = _finish_report(
                    report, root, resume=resume, options=options, input_path=str(source), **pinned_options,
                    duration_ms=int((monotonic() - started) * 1000),
                    status="interrupted" if interrupted else "failed" if state[3] else None,
                    archive_summary=archive_summary, import_options=import_options,
                )
                if resume and not json_output:
                    print(f"MBOX report: {report_path}", file=sys.stderr)
            except KeyboardInterrupt:
                if json_output:
                    raise  # keep_interrupt handles it.
                report_interrupted = True
            except OSError as exc:
                report_failed = True
                report_error_message = json.dumps(str(exc), ensure_ascii=True) if archive_input else str(exc)

    # Report diagnostics run after the report spool has closed cleanly, so a
    # secondary cleanup OSError never prints a second error or drops stdout.
    if report_interrupted:
        print("MBOX report publication interrupted; previous report retained if present", file=sys.stderr)
        return 130
    if report_failed:
        if json_output:
            _print_json_error(
                "report_write_failed",
                "Make the output directory writable, or omit --report; converted files are kept.",
            )
        else:
            print(f"MBOX report could not be written: {report_error_message}", file=sys.stderr)
        if not (json_output and interrupted):
            return 1

    written, skipped, failures, _fatal, _samples, recovery_counts = state
    if json_output:
        # Inside this function, so that SIGTERM/SIGHUP is raised again only
        # after the single terminal envelope is serialized and flushed.
        global _DEFER_TERMINATION_SIGNAL
        while True:
            try:
                serialized = _format_json(envelope()) + "\n"
                break
            except KeyboardInterrupt:
                interrupted = True
        previous_defer = _DEFER_TERMINATION_SIGNAL
        _DEFER_TERMINATION_SIGNAL = True
        sigint_deferred = False
        previous_sigint: Any = None
        defer_sigint = (
            threading.current_thread() is threading.main_thread()
            and signal.getsignal(signal.SIGINT) is not signal.SIG_IGN
        )
        if defer_sigint:
            def _defer_sigint(_signum: int, _frame: object) -> None:
                nonlocal sigint_deferred
                sigint_deferred = True

            previous_sigint = signal.signal(signal.SIGINT, _defer_sigint)
        try:
            sys.stdout.write(serialized)
            sys.stdout.flush()
        finally:
            if defer_sigint:
                signal.signal(signal.SIGINT, previous_sigint)
            _DEFER_TERMINATION_SIGNAL = previous_defer
        if sigint_deferred:
            interrupted = True
        return 1 if report_failed else 130 if interrupted else 1 if failures else 0
    print(f"MBOX: {written + skipped} succeeded, {failures} errors" +
          (" (interrupted)" if interrupted else ""), file=sys.stderr)
    if resume:
        print(
            "MBOX recovery: " + ", ".join(f"{count} {status}" for status, count in recovery_dict(recovery_counts).items()),
            file=sys.stderr,
        )
    return 130 if interrupted else 1 if failures else 0
