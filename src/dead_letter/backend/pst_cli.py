"""CLI run of one Outlook ``.pst`` archive."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from time import monotonic
from typing import Any

from dead_letter.backend.cli import (
    _print_conversion_error, _print_json, _print_json_error, _printable_line, _INPUT_HINT,
)
from dead_letter.backend.mbox_cli import _terminate_after_cleanup
from dead_letter.core.mbox_isolation import WorkerBudgets
from dead_letter.core.pst import (
    DEFAULT_PST_TIMEOUT_SECONDS, PstError, PstItemResult, PstResult, convert_pst,
)
from dead_letter.core.pst_isolation import default_pst_output, open_pst_output
from dead_letter.core.report import ReportEntry, build_report
from dead_letter.core.types import ConvertOptions

# Fixed hints by error code: no message or path of an archive is ever part of one.
_HINTS = {
    "ost_unsupported": "Export the mailbox from Outlook to .pst, or save messages as .msg; .ost files are not supported.",
    "pst_backend_unavailable": "Install the optional native package dead-letter-pst: from a dead-letter source "
                               "checkout, run uv pip install ./packages/dead-letter-pst.",
    "pst_invalid_format": "Pass a .pst archive that Outlook can open.",
    "pst_unsupported_version": "Open the archive in Outlook and export it to a new .pst file.",
    "pst_unsupported_encryption": "Export the mail to a new .pst file without this protection.",
    "pst_unreadable": "Repair a copy of the archive with Outlook's Inbox Repair tool, then run again.",
    "pst_source_changed": "Close Outlook or convert a copy of the archive; converted files are kept.",
    "pst_output_inside_source": "Choose an --output directory that is not the .pst file.",
    "pst_output_unusable": "Choose an --output directory that exists or can be created.",
    "pst_budget_unsupported": "Remove the resource budget that this platform does not support.",
    "pst_budget_apply_failed": "Remove the resource budgets, or run on a system that can apply them.",
    "pst_enumerate_timeout": "Raise --pst-timeout; listing the archive may take ten times that long.",
    "pst_enumerate_resource_limit": "Raise the --pst-... resource budgets.",
    "pst_worker_crashed": "The archive crashed the reader; repair a copy with Outlook's Inbox Repair tool.",
}
_DEFAULT_HINT = "Check the archive and --output; run again without --json to see the details."


def refuse_ost(args: argparse.Namespace, name: str) -> int:
    """Refuse an ``.ost`` file by its name."""
    return _refuse(args, name, "ost_unsupported", "Outlook .ost files are offline Exchange caches and are not "
                   "supported; export to .pst or .msg instead")


def _refuse(args: argparse.Namespace, name: str, code: str, message: str) -> int:
    if args.json:
        _print_json_error(code, _HINTS.get(code, _DEFAULT_HINT))
    else:
        _print_conversion_error(name, message, code)
    return 1


def _entry(item: PstItemResult, root: Path) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "source": item.source,
        "output": None if item.output is None else item.output.relative_to(root).as_posix(),
        "node_id": item.node_id,
        "folder": item.folder,
        "message_class": item.message_class,
        "success": item.success,
    }
    if item.error_code is not None:
        entry["error_code"] = item.error_code
    return entry


def _status(result: PstResult, *, interrupted: bool) -> str:
    if interrupted:
        return "interrupted"
    if result.error_code is not None or (result.failed and not result.converted):
        return "failed"
    return "succeeded" if result.success and not result.truncated else "completed_with_errors"


def _skipped(result: PstResult) -> dict[str, Any]:
    return {"total": result.skipped_non_mail.total, "by_class": dict(result.skipped_non_mail.by_class)}


def _summary(result: PstResult) -> dict[str, int]:
    return {
        "total": len(result.items),
        "written": sum(item.output is not None for item in result.items),
        "skipped": sum(item.success and item.output is None for item in result.items),
        "errors": result.failed,
    }


def _write_report(
    result: PstResult, options: ConvertOptions, input_path: Path, *, status: str, duration_ms: int,
) -> Path:
    entries = [
        ReportEntry(
            source=item.source, output=_entry(item, result.output)["output"], success=item.success,
            diagnostics=item.diagnostics,
            error=None if item.error_code is None else {
                "code": item.error_code, "message": item.error or "", "stage": "worker",
            },
        )
        for item in result.items
    ]
    report = build_report(
        entries=entries, options=options, job_id="cli", job_status=status, duration_ms=duration_ms,
        input_path=str(input_path), input_mode="pst", total=len(entries),
    )
    report["pst"] = {
        "format": result.format, "skipped_non_mail": _skipped(result), "truncated": result.truncated,
        "unreadable_folders": result.unreadable_folders, "error_code": result.error_code,
    }
    with open_pst_output(result.source, result.output) as output:
        return output.write_report(report)


@_terminate_after_cleanup
def run_pst(args: argparse.Namespace, supplied: Path, input_path: Path, options: ConvertOptions) -> int:
    """Convert one archive and print its result. ``input_path`` is ``supplied`` resolved."""
    started = monotonic()
    name = supplied.name
    budgets = WorkerBudgets(args.pst_memory_mib, args.pst_cpu_seconds, args.pst_max_output_mib)
    finished: list[PstItemResult] = []

    def on_item(item: PstItemResult) -> None:
        finished.append(item)
        if item.error_code is not None and not args.json:
            _print_conversion_error(item.source, item.error or "", item.error_code)

    interrupted = False
    try:
        result = convert_pst(
            supplied, output=args.output, options=options, bundle=args.bundle,
            timeout_seconds=DEFAULT_PST_TIMEOUT_SECONDS if args.pst_timeout is None else args.pst_timeout,
            workers=1 if args.pst_workers is None else args.pst_workers, budgets=budgets, on_item=on_item,
        )
    except KeyboardInterrupt:
        # What was published stays, so the result has to name it.
        interrupted = True
        result = PstResult(
            input_path, _output_root(input_path, args.output), "unicode", items=finished,
            converted=sum(item.success for item in finished), failed=sum(not item.success for item in finished),
            dry_run=options.dry_run,
        )
    except PstError as exc:
        return _refuse(args, name, exc.code, exc.message)
    except OSError as exc:
        return _fail(args, name, str(exc), code="input_unusable", hint=_INPUT_HINT)
    except ValueError as exc:
        return _fail(
            args, name, str(exc), code="pst_invalid_option",
            hint="Check the values of the --pst-... options; --pst-timeout is in seconds and --pst-workers is 1 to 32 "
                 "or auto.",
        )

    status = _status(result, interrupted=interrupted)
    if result.error_code is not None and not args.json:
        _print_conversion_error(name, result.error or "", result.error_code)
    report_path: Path | None = None
    if options.report and (result.items or result.error_code is None):
        try:
            report_path = _write_report(
                result, options, input_path, status=status, duration_ms=int((monotonic() - started) * 1000),
            )
        except (OSError, ValueError) as exc:
            code, hint = "report_write_failed", (
                "Make the output directory writable, or omit --report; converted files are kept."
            )
            return _fail(args, name, f"cannot write report: {exc}", code=code, hint=hint)

    if args.json:
        if result.error_code is not None and not result.items:
            # Nothing was converted: one error, as for every other unusable input.
            _print_json_error(result.error_code, _HINTS.get(result.error_code, _DEFAULT_HINT))
            return 1
        _print_json({
            "schema_version": 1,
            "mode": "pst",
            "status": status,
            "error_code": result.error_code,
            "dry_run": options.dry_run,
            "bundle": args.bundle,
            "preset": args.preset,
            "input_path": str(input_path),
            "output_root": str(result.output),
            "report_path": None if report_path is None else str(report_path),
            "format": None if interrupted else result.format,
            "store_name": result.store_name,
            "converted": result.converted,
            "failed": result.failed,
            "skipped_non_mail": _skipped(result),
            "truncated": result.truncated,
            "unreadable_folders": result.unreadable_folders,
            "summary": _summary(result),
            "items": [_entry(item, result.output) for item in result.items],
        })
    else:
        _print_summary(result, interrupted=interrupted)
    if interrupted:
        return 130
    return 0 if result.success and not result.truncated else 1


def _output_root(input_path: Path, output: str | None) -> Path:
    from dead_letter.backend.filesystem import resolve_path

    return resolve_path(default_pst_output(input_path) if output is None else Path(output).expanduser())


def _fail(args: argparse.Namespace, name: str, message: str, *, code: str, hint: str) -> int:
    if args.json:
        _print_json_error(code, hint)
    else:
        _print_conversion_error(name, message, code)
    return 1


def _print_summary(result: PstResult, *, interrupted: bool) -> None:
    line = f"PST: {result.converted} converted, {result.failed} errors"
    if total := result.skipped_non_mail.total:
        classes = ", ".join(f"{name}: {count}" for name, count in result.skipped_non_mail.by_class.items())
        line += f", {total} non-mail items skipped ({_printable_line(classes, stream=sys.stderr)})"
    if result.unreadable_folders:
        line += f", {result.unreadable_folders} folders could not be read completely"
    if result.truncated:
        line += ", stopped at the limit on folders or items"
    print(line + (" (interrupted)" if interrupted else ""), file=sys.stderr)
