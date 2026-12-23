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
from typing import Any, ParamSpec

from dead_letter.backend.cli import _print_json, _print_json_error
from dead_letter.backend.filesystem import resolve_path
from dead_letter.core.mbox import MboxLimits, UnescapeMode
from dead_letter.core.mbox_import import convert_mbox
from dead_letter.core.mbox_archive import _convert_mbox_archive
from dead_letter.core.mbox_isolation import MboxBudgetError
from dead_letter.core.stream_report import StreamingReport
from dead_letter.core.types import ConvertOptions

P = ParamSpec("P")

# An archive can hold any number of failures; --json lists only the first ones.
CLI_MAX_MBOX_JSON_FAILURES = 20


def _finish_report(report: StreamingReport, root: Path, *, resume: bool, **kwargs) -> Path:
    if not resume:
        return report.finish(root, **kwargs)
    from dead_letter.core._pipeline import _open_collision_safe_output
    handle, reserved = _open_collision_safe_output(root / ".dead-letter-report.json")
    try:
        handle.close()
        return report.finish(root, filename=reserved.name, **kwargs)
    except BaseException:
        reserved.unlink(missing_ok=True)
        raise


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
    archive_input: bool = False,
    member: str | None = None,
    staging_dir: str | None = None,
    resume: bool = False,
    json_output: bool = False,
    preset: str | None = None,
) -> int:
    if resume and (archive_input or options.dry_run):
        if json_output:
            _print_json_error(
                "mbox_resume_unsupported",
                "Remove --mbox-resume, or use it with a flat .mbox file and without --dry-run.",
            )
        else:
            print("MBOX resume does not support dry runs or compressed input", file=sys.stderr)
        return 1
    root = (
        resolve_path(Path(output).expanduser()) if output is not None
        else resolve_path(Path(source).expanduser()).with_suffix(".markdown")
    )
    started = monotonic()
    total = failures = written = skipped = 0
    failure_samples: list[dict[str, Any]] = []
    interrupted = False
    fatal = False
    report_path: Path | None = None
    report_failed = False
    recovery_counts = dict.fromkeys(("new", "reused", "recovered", "retried"), 0)
    archive_summary = {} if archive_input else None
    max_message_bytes = max_message_mib * 1024 * 1024
    max_line_bytes = 1024 * 1024

    def envelope() -> dict[str, Any]:
        # The sum, not total: an interrupt can land between two counters.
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
            "failures": failure_samples,
            "omitted_failures": max(0, failures - len(failure_samples)),
            "recovery_counts": dict(recovery_counts) if resume else None,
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
        stack.push(keep_interrupt)
        report = stack.enter_context(StreamingReport()) if options.report else None
        try:
            limits = MboxLimits(max_message_bytes=max_message_bytes)
            max_line_bytes = limits.max_line_bytes
            convert = _convert_mbox_archive if archive_input else convert_mbox
            archive_options: dict[str, Any] = dict(member=member, staging_dir=staging_dir, archive_summary=archive_summary) if archive_input else {}
            if resume:
                archive_options["resume"] = True
            # Finish importer cleanup (and release the resume lock) before the
            # report claims success, including when Ctrl-C closes the iterator.
            with closing(convert(
                source, output=root, options=options, limits=limits,
                unescape=unescape, bundles=bundles, timeout_seconds=timeout_seconds,
                memory_limit_mib=memory_limit_mib, cpu_seconds=cpu_seconds, max_output_mib=max_output_mib,
                **archive_options,
            )) as results:
                for item in results:
                    total += 1
                    fatal = fatal or item.mbox is None
                    if not item.success:
                        failures += 1
                        if len(failure_samples) < CLI_MAX_MBOX_JSON_FAILURES:
                            failure_samples.append({
                                "index": item.mbox["index"] if item.mbox is not None else None,
                                "error_code": (item.error or {}).get("code") or "conversion_error",
                            })
                    elif item.output is None:
                        skipped += 1
                    else:
                        written += 1
                    entry = {"source": item.source, "output": None, "success": item.success}
                    if item.output is not None:
                        entry["output"] = item.output.relative_to(root).as_posix()
                    if item.mbox is not None:
                        entry["mbox"] = item.mbox
                    if item.diagnostics is not None:
                        entry["diagnostics"] = item.diagnostics
                    recovery = getattr(item, "recovery", None)
                    if recovery is not None:
                        entry["recovery"] = recovery
                        recovery_counts[recovery["status"]] += 1
                    if item.error is not None:
                        entry["error"] = item.error
                        if not json_output:
                            label = json.dumps(item.source, ensure_ascii=True) if archive_input else item.source
                            print(f"{label}: {item.error['code']}: {item.error['message']}", file=sys.stderr)
                    if report is not None:
                        report.append(entry)
        except KeyboardInterrupt:
            interrupted = True
        except (OSError, ValueError, RuntimeError) as exc:
            # RuntimeError: the archive importer re-raises an archive parser
            # failure it does not recognize.
            if json_output:
                _print_json_error(
                    exc.code if isinstance(exc, MboxBudgetError) else "mbox_import_failed",
                    "Check --output and the MBOX limits; run again without --json to see the details.",
                )
                return 1
            message = json.dumps(str(exc), ensure_ascii=True) if archive_input else str(exc)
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
                                  "max_output_mib": max_output_mib}
                if resume:
                    import_options.update(resume=True, recovery_counts=recovery_counts)
                report_path = _finish_report(
                    report, root, resume=resume, options=options, input_path=str(source),
                    duration_ms=int((monotonic() - started) * 1000),
                    status="interrupted" if interrupted else "failed" if fatal else None,
                    archive_summary=archive_summary, import_options=import_options,
                )
                if resume and not json_output:
                    print(f"MBOX report: {report_path}", file=sys.stderr)
            except KeyboardInterrupt:
                if json_output:
                    raise  # keep_interrupt handles it.
                print("MBOX report publication interrupted; previous report retained if present", file=sys.stderr)
                return 130
            except OSError as exc:
                report_failed = True
                if json_output:
                    _print_json_error(
                        "report_write_failed",
                        "Make the output directory writable, or omit --report; converted files are kept.",
                    )
                else:
                    message = json.dumps(str(exc), ensure_ascii=True) if archive_input else str(exc)
                    print(f"MBOX report could not be written: {message}", file=sys.stderr)
                # An interrupted --json run still owes its terminal envelope.
                if not (json_output and interrupted):
                    return 1
    if json_output:
        # Inside this function, so that SIGTERM/SIGHUP is raised again only
        # after the envelope is out.
        try:
            payload = envelope()
        except KeyboardInterrupt:
            interrupted = True
            payload = envelope()
        _print_json(payload)
        return 1 if report_failed else 130 if interrupted else 1 if failures else 0
    print(f"MBOX: {total - failures} succeeded, {failures} errors" +
          (" (interrupted)" if interrupted else ""), file=sys.stderr)
    if resume:
        print("MBOX recovery: " + ", ".join(f"{count} {status}" for status, count in recovery_counts.items()), file=sys.stderr)
    return 130 if interrupted else 1 if failures else 0
