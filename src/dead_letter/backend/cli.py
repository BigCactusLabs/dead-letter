"""CLI entrypoint for dead-letter."""

from __future__ import annotations

import argparse
import errno
import json
import os
import re
import stat
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stdout
from dataclasses import replace
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, BinaryIO, Literal, cast

from dead_letter import __version__
from dead_letter.backend.filesystem import (
    expand_user_path,
    path_exists,
    path_is_dir,
    path_is_file,
    resolve_path,
    resolve_user_path,
)
from dead_letter.core.presets import PRESET_NAMES, resolve_preset_flags
from dead_letter.core.report import ReportEntry, build_report, write_report
from dead_letter.core.types import BundleResult, ConversionOutput, ConvertOptions, ConvertResult, ThreadMode, ThreadOrder

if TYPE_CHECKING:
    from dead_letter.core.apple_mail import AppleMailMboxClassification, StoreOutput
    from dead_letter.core.maildir import PinnedOutput

SUBCOMMANDS = frozenset({"convert", "watch", "doctor", "diagnostics"})
_INPUT_HINT = (
    "Pass a readable .eml, .emlx or .msg file, a directory of them, or a .mbox, .zip, .tgz, .tar.gz or .pst archive."
)

_MSG_FAILURE_HINTS = {
    "msg_invalid_format": "The .msg file is not an Outlook message; save it again from Outlook as .msg or .eml.",
    "msg_truncated": "The .msg file is incomplete; copy it or save it from Outlook again.",
    "msg_budget_exceeded": "The .msg file is over the size or part limits; save it from Outlook as .eml instead.",
}

_CONVERT_EXAMPLES = """\
Examples:
  dead-letter convert mail.eml
  dead-letter convert 12345.emlx
  dead-letter convert message.msg
  dead-letter convert inbox/ --output notes/ --report
  dead-letter convert Maildir/ --output notes/
  dead-letter convert mail.eml --thread-mode structured
  dead-letter convert mail.eml --preset clean --no-strip-disclaimers
  dead-letter convert inbox/ --output notes/ --json
  dead-letter convert mail.eml --stdout > mail.md
  dead-letter convert - --stdout < mail.eml > mail.md
  dead-letter convert export.mbox --output notes/ --mbox-bundles
  dead-letter convert archive.pst --output notes/ --bundle
  dead-letter convert -- -file.eml
"""

_WATCH_EXAMPLES = """\
Examples:
  dead-letter watch inbox/ --output notes/
  dead-letter watch inbox/ --output cabinet/ --bundle
  dead-letter watch inbox/ --output cabinet/ --bundle --source-handling move
  dead-letter watch inbox/ --output notes/ --preset clean --no-existing --json
"""

_DIAGNOSTICS_EXAMPLES = """\
Examples:
  dead-letter diagnostics mail.eml
  dead-letter diagnostics 12345.emlx
  dead-letter diagnostics message.msg
  dead-letter diagnostics mail.eml --preset clean --json
  dead-letter diagnostics -- -file.eml
"""


def core_convert(
    path: str | Path,
    *,
    output: str | Path | None = None,
    options: ConvertOptions | None = None,
) -> ConvertResult:
    """Convert one file, loading the conversion pipeline on first use."""
    from dead_letter.core._pipeline import convert
    return convert(path, output=output, options=options)


def core_convert_dir(
    directory: str | Path,
    *,
    output: str | Path | None = None,
    options: ConvertOptions | None = None,
) -> list[ConvertResult]:
    """Convert a directory, loading the conversion pipeline on first use."""
    from dead_letter.core._pipeline import convert_dir
    return convert_dir(directory, output=output, options=options)


def core_convert_maildir(
    directory: str | Path,
    *,
    output: str | Path | None = None,
    options: ConvertOptions | None = None,
    pinned_output: PinnedOutput | None = None,
) -> list[ConvertResult]:
    """Convert a Maildir, loading the conversion pipeline on first use."""
    from dead_letter.core.maildir import _convert_maildir
    return _convert_maildir(directory, output=output, options=options, pinned_output=pinned_output)


def core_render_markdown(
    path: str | Path,
    *,
    options: ConvertOptions | None = None,
) -> tuple[ConvertResult, str | None]:
    """Render one file in memory, loading the conversion pipeline on first use."""
    from dead_letter.core._pipeline import render_eml_to_markdown
    return render_eml_to_markdown(path, options=options)


def core_convert_stream(
    stream: BinaryIO,
    *,
    source_name: str,
    options: ConvertOptions | None = None,
) -> ConversionOutput:
    """Convert one message from a binary stream, loading the conversion pipeline on first use."""
    from dead_letter.core._pipeline import convert_stream
    return convert_stream(stream, source_name=source_name, options=options)


def core_diagnostics(
    path: str | Path,
    *,
    options: ConvertOptions | None = None,
) -> tuple[BundleResult, dict[str, Any] | None]:
    """Inspect one file as a dry-run bundle, loading the conversion pipeline on first use."""
    from dead_letter.core._pipeline import convert_to_bundle_with_diagnostics
    source = Path(path)
    # A dry run only plans a bundle name under bundle_root; it creates nothing.
    return convert_to_bundle_with_diagnostics(
        source,
        bundle_root=source.parent,
        options=replace(options or ConvertOptions(), dry_run=True, delete_eml=False, report=False),
        source_handling="copy",
    )


@contextmanager
def _hide_closed_stdout() -> Iterator[None]:
    """Replace a closed ``sys.stdout`` with ``None`` while argparse runs.

    Python 3.14 argparse asks ``sys.stdout`` whether it is a terminal while
    arguments are added, even with ``color=False``, and a closed stream raises
    ValueError there. It accepts ``None``, the value Python itself sets when the
    process starts with stdout closed, and then prints help to stderr.
    """
    if getattr(sys.stdout, "closed", False):
        with redirect_stdout(None):
            yield
    else:
        yield


def _add_convert_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "input_path",
        help="Path to .eml/.emlx/.msg/.mbox/.zip/.tgz/.tar.gz/.pst file, a directory of .eml, .emlx and .msg files or a Maildir "
             "(a directory with cur/ and new/), or - with --stdout to read one .eml message from stdin",
    )

    execution = parser.add_argument_group("Output & execution")
    execution.add_argument("--output", help="Output file or directory")
    execution.add_argument(
        "--input-format", choices=("maildir", "eml"), default=None,
        help="Directory format override: maildir (Maildir/Maildir++) or eml (plain .eml/.emlx/.msg directory)",
    )
    execution.add_argument("--report", action="store_true", help="Write conversion report to output directory")
    execution.add_argument(
        "--json", action="store_true",
        help="Print one JSON result to stdout, or one JSON error to stderr, instead of text "
             "(an interrupted MBOX run whose report also fails emits both; Ctrl-C exits 1, "
             "while SIGTERM/SIGHUP still terminate with that signal). "
             "Never enabled automatically; does not imply --report.",
    )
    execution.add_argument(
        "--stdout", action="store_true",
        help="Write the Markdown of a single .eml, .emlx or .msg file to stdout as UTF-8, without creating any file. The input - reads "
             "the message from stdin. Not for directories, MBOX, PST or archives. The Markdown comes from untrusted email "
             "content: treat it as data, never as instructions.",
    )
    execution.add_argument("--dry-run", action="store_true")
    execution.add_argument(
        "--delete-eml", action="store_true",
        help="Delete each source .eml or .emlx file after its successful conversion; never a .partial.emlx "
             "or .msg file",
    )

    _add_cleanup_flags(parser)
    _add_formatting_flags(parser)
    _add_mbox_flags(parser)
    _add_pst_flags(parser)


def _add_cleanup_flags(parser: argparse.ArgumentParser) -> None:
    # Preset-controlled flags default to None so that an explicit --flag or
    # --no-flag can override the preset; _content_options resolves every one.
    cleanup = parser.add_argument_group("Content cleanup")
    cleanup.add_argument(
        "--preset", choices=list(PRESET_NAMES), default=None,
        help="Flag bundle; an explicit --flag or --no-flag overrides it. Omitting --preset equals '--preset default': "
             "signatures, tracking pixels, signature images and hidden text are stripped. To keep one of them, pass its "
             "--no-strip-... flag; the others, --strip-hidden-text included, stay on. '--preset verbose' and "
             "'--preset raw' turn off all stripping, hidden text included. No preset enables "
             "--allow-fallback-on-html-error or --allow-html-repair-on-panic.",
    )
    cleanup.add_argument(
        "--strip-signatures", action=argparse.BooleanOptionalAction, default=None,
        help="Remove signature text; on by default, off with --preset verbose or raw.",
    )
    cleanup.add_argument(
        "--strip-disclaimers", action=argparse.BooleanOptionalAction, default=None,
        help="Remove trailing disclaimers; off by default, on with --preset clean.",
    )
    cleanup.add_argument(
        "--strip-quoted-headers", action=argparse.BooleanOptionalAction, default=None,
        help="Remove the attribution line of quoted replies; off by default, on with --preset clean.",
    )
    cleanup.add_argument(
        "--strip-signature-images", action=argparse.BooleanOptionalAction, default=None,
        help="Remove signature logos and icons; on by default, off with --preset verbose or raw.",
    )
    cleanup.add_argument(
        "--strip-tracking-pixels", action=argparse.BooleanOptionalAction, default=None,
        help="Remove tracking pixels; on by default, off with --preset verbose or raw.",
    )
    cleanup.add_argument(
        "--strip-hidden-text", action=argparse.BooleanOptionalAction, default=None,
        help="Remove CSS/HTML-hidden text and Unicode tag characters (prompt-injection defence); on by default, "
             "off with --preset verbose or raw.",
    )


def _add_formatting_flags(parser: argparse.ArgumentParser) -> None:
    formatting = parser.add_argument_group("Thread & formatting")
    formatting.add_argument(
        "--thread-mode",
        type=ThreadMode,
        choices=list(ThreadMode),
        default=ThreadMode.LATEST,
        help="Thread history rendering: latest (default) or structured.",
    )
    formatting.add_argument(
        "--thread-order",
        type=ThreadOrder,
        choices=list(ThreadOrder),
        default=ThreadOrder.OLDEST_FIRST,
        help="Section order in structured mode (default: oldest-first).",
    )
    formatting.add_argument("--embed-inline-images", action=argparse.BooleanOptionalAction, default=None)
    formatting.add_argument("--include-all-headers", action=argparse.BooleanOptionalAction, default=None)
    formatting.add_argument("--include-raw-html", action=argparse.BooleanOptionalAction, default=None)
    formatting.add_argument("--no-calendar-summary", action="store_true")
    formatting.add_argument("--allow-fallback-on-html-error", action="store_true")
    formatting.add_argument("--allow-html-repair-on-panic", action="store_true")


def _parse_mbox_workers(value: str) -> int | Literal["auto"]:
    """Parse the form only; the importer checks the range like other worker limits."""
    if value == "auto":
        return "auto"
    try:
        return int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be an integer or 'auto'") from None


def _add_mbox_flags(parser: argparse.ArgumentParser) -> None:
    mbox = parser.add_argument_group("MBOX & archive options")
    mbox.add_argument(
        "--mbox-unescape", choices=["preserve", "mboxrd", "mboxo", "mboxcl", "mboxcl2"], default=None,
        help="MBOX body From-quoting policy, or opt-in Content-Length framing (mboxcl, mboxcl2); "
             "preserve is loss-averse (default).",
    )
    mbox.add_argument(
        "--max-message-mib", type=int, default=None,
        help="MBOX: maximum stored bytes per message in MiB (default: 64).",
    )
    mbox.add_argument(
        "--mbox-bundles", action="store_true",
        help="MBOX: write Cabinet-style message.md, source.eml and attachment bundles.",
    )
    mbox.add_argument(
        "--mbox-resume", action="store_true",
        help="MBOX: journal Markdown or bundle imports and verify every output on rerun; requires no-replace publication support.",
    )
    mbox.add_argument("--mbox-member", metavar="NAME", help="Archive: exact .mbox member name")
    mbox.add_argument("--mbox-staging-dir", metavar="DIR", help="Archive: parent directory for private staging")

    limits = parser.add_argument_group("MBOX worker limits")
    limits.add_argument(
        "--mbox-timeout", type=float, default=None, metavar="SECONDS",
        help="MBOX: opt into a subprocess per message with this worker time budget.",
    )
    limits.add_argument(
        "--mbox-memory-mib", type=int, default=None, metavar="MIB",
        help="MBOX worker mode: memory limit in MiB; address space on Linux, committed memory on Windows (not RSS).",
    )
    limits.add_argument(
        "--mbox-cpu-seconds", type=int, default=None, metavar="SECONDS",
        help="MBOX worker mode: CPU-time limit (Linux, macOS); user-mode CPU time on Windows.",
    )
    limits.add_argument(
        "--mbox-max-output-mib", type=int, default=None, metavar="MIB",
        help="MBOX worker mode: maximum size of each file a worker writes, in MiB (Linux, macOS).",
    )
    limits.add_argument(
        "--mbox-workers", type=_parse_mbox_workers, default=None, metavar="N|auto",
        help="MBOX worker mode: convert up to N messages at once, 1 to 32, or auto for at most 4 (default: 1); "
             "the limits above apply to each worker.",
    )


def _add_pst_flags(parser: argparse.ArgumentParser) -> None:
    pst = parser.add_argument_group(
        "Outlook PST options", "A .pst archive needs the optional native package dead-letter-pst and is never changed.",
    )
    pst.add_argument(
        "--bundle", action="store_true",
        help="PST: write a directory with message.md and attachments/ for each message.",
    )
    pst.add_argument(
        "--pst-timeout", type=float, default=None, metavar="SECONDS",
        help="PST: time budget of each worker process (default: 30).",
    )
    pst.add_argument(
        "--pst-workers", type=_parse_mbox_workers, default=None, metavar="N|auto",
        help="PST: run up to N workers at once, 1 to 32, or auto for at most 4 (default: 1); each limit applies to "
             "each worker.",
    )
    pst.add_argument(
        "--pst-memory-mib", type=int, default=None, metavar="MIB",
        help="PST: memory limit of each worker in MiB (Linux, Windows).",
    )
    pst.add_argument(
        "--pst-cpu-seconds", type=int, default=None, metavar="SECONDS", help="PST: CPU-time limit of each worker.",
    )
    pst.add_argument(
        "--pst-max-output-mib", type=int, default=None, metavar="MIB",
        help="PST: maximum size of each file a worker writes, in MiB (Linux, macOS).",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dead-letter",
        description="Convert .eml, Apple Mail .emlx and Outlook .msg files and .mbox and .pst archives to Markdown.",
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subs = parser.add_subparsers(dest="command")

    convert_parser = subs.add_parser(
        "convert", help="Convert email exports to Markdown",
        epilog=_CONVERT_EXAMPLES, formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    _add_convert_flags(convert_parser)

    watch_parser = subs.add_parser(
        "watch", help="Watch a directory and convert arriving .eml files (requires dead-letter[cli])",
        epilog=_WATCH_EXAMPLES, formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    watch_parser.add_argument("input_dir", help="Directory to watch recursively for .eml files")
    watch_exec = watch_parser.add_argument_group("Watch & output")
    watch_exec.add_argument("--output", required=True, help="Output directory for converted Markdown or bundles")
    watch_exec.add_argument(
        "--bundle", action="store_true",
        help="Write Cabinet-style bundles (message.md, source .eml, attachments/) instead of flat Markdown files",
    )
    watch_exec.add_argument(
        "--source-handling", choices=("copy", "move"), default=None,
        help="Bundle mode only: copy (default) or move each source .eml into its bundle",
    )
    watch_exec.add_argument(
        "--no-existing", action="store_true",
        help="Skip existing .eml files at startup and convert only newly arriving or modified files",
    )
    watch_exec.add_argument("--dry-run", action="store_true", help="Inspect arriving .eml files without writing outputs")
    watch_exec.add_argument(
        "--delete-eml", action="store_true",
        help="Flat mode only: delete each source .eml after successful conversion",
    )
    watch_exec.add_argument(
        "--json", action="store_true",
        help="Emit one ASCII-escaped JSON event per line (NDJSON) on stdout, or one JSON error on stderr",
    )
    _add_cleanup_flags(watch_parser)
    _add_formatting_flags(watch_parser)

    diagnostics_parser = subs.add_parser(
        "diagnostics", help="Inspect the conversion quality of one .eml, .emlx or .msg file without writing files",
        epilog=_DIAGNOSTICS_EXAMPLES, formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    diagnostics_parser.add_argument("input_path", help="Path to one .eml, .emlx or .msg file")
    diagnostics_parser.add_argument(
        "--json", action="store_true", help="Print one JSON result to stdout, or one JSON error to stderr",
    )
    _add_cleanup_flags(diagnostics_parser)
    _add_formatting_flags(diagnostics_parser)

    doctor_parser = subs.add_parser("doctor", help="Check runtime environment", allow_abbrev=False)
    doctor_parser.add_argument("--json", action="store_true", help="Output as JSON")
    return parser


def _content_options(args: argparse.Namespace) -> ConvertOptions:
    """Resolve the flags that ``convert`` and ``diagnostics`` share."""
    flags = resolve_preset_flags(args.preset, {
        "strip_signatures": args.strip_signatures,
        "strip_disclaimers": args.strip_disclaimers,
        "strip_quoted_headers": args.strip_quoted_headers,
        "strip_signature_images": args.strip_signature_images,
        "strip_tracking_pixels": args.strip_tracking_pixels,
        "strip_hidden_text": args.strip_hidden_text,
        "embed_inline_images": args.embed_inline_images,
        "include_all_headers": args.include_all_headers,
        "include_raw_html": args.include_raw_html,
        # A plain store_true flag: absent means "not given", not an override.
        "no_calendar_summary": args.no_calendar_summary or None,
    })
    return ConvertOptions(
        **flags,
        allow_fallback_on_html_error=args.allow_fallback_on_html_error,
        allow_html_repair_on_panic=args.allow_html_repair_on_panic,
        thread_mode=args.thread_mode,
        thread_order=args.thread_order,
    )


def _to_core_options(args: argparse.Namespace) -> ConvertOptions:
    return replace(
        _content_options(args),
        # Kept for a dry run, which deletes nothing: core uses it to preview the
        # inline images that a deleting run embeds.
        delete_eml=args.delete_eml,
        dry_run=args.dry_run,
        report=args.report,
    )


def _report_directory(input_path: Path, output: str | Path | None) -> Path:
    if output is None:
        return input_path if input_path.is_dir() else input_path.parent

    output_path = Path(output).expanduser()
    if output_path.suffix.lower() == ".md":
        return output_path.parent
    return output_path


def _report_status(results: list[ConvertResult]) -> str:
    failures = sum(1 for item in results if not item.success)
    successes = len(results) - failures
    if failures and successes:
        return "completed_with_errors"
    if failures:
        return "failed"
    return "succeeded"


def _report_source(result: ConvertResult, *, input_path: Path, mode: str) -> str:
    if mode in {"directory", "maildir"}:
        try:
            return result.source.relative_to(input_path).as_posix()
        except ValueError:
            pass
    return result.source.name


def _report_output(result: ConvertResult, *, report_dir: Path) -> str | None:
    if result.output is None:
        return None
    try:
        return result.output.relative_to(report_dir).as_posix()
    except ValueError:
        return str(result.output)


def _write_cli_report(
    *,
    input_path: Path,
    mode: str,
    output: str | Path | None,
    options: ConvertOptions,
    results: list[ConvertResult],
    duration_ms: int,
    pinned_output: PinnedOutput | None = None,
    store_output: StoreOutput | None = None,
) -> Path:
    if store_output is not None:
        # Always the validated directory itself, also when its name ends in .md.
        report_dir = store_output.root
    elif pinned_output is not None:
        # Always the notes directory of a Maildir, also when it is named like a .md file.
        report_dir = pinned_output.path
    else:
        report_dir = resolve_path(_report_directory(input_path, output))
        report_dir.mkdir(parents=True, exist_ok=True)
    entries = [
        ReportEntry(
            source=_report_source(result, input_path=input_path, mode=mode),
            output=_report_output(result, report_dir=report_dir),
            success=result.success,
            error=None
            if result.success
            else {
                "code": result.error_code or "conversion_error",
                "message": result.error or "unknown conversion error",
                "stage": "core",
            },
        )
        for result in results
    ]
    report = build_report(
        entries=entries,
        # A dry run deletes nothing, and its report says so.
        options=replace(options, delete_eml=options.delete_eml and not options.dry_run),
        job_id="cli",
        job_status=_report_status(results),
        duration_ms=duration_ms,
        input_path=str(input_path),
        input_mode=mode,
        total=len(results),
    )
    if store_output is not None:
        return store_output.write_report(report)
    if pinned_output is not None:
        return _write_pinned_report(report, pinned_output)
    return write_report(report, report_dir)


def _write_pinned_report(report: dict[str, Any], output: PinnedOutput) -> Path:
    """``write_report`` into the directory pinned before the conversion; OSError if it was replaced."""
    target = output.path / ".dead-letter-report.json"
    # Before the file is created: without a dir_fd, one left in a directory moved away cannot be removed.
    content = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    with output.create(f".{target.name}.{uuid.uuid4().hex}.tmp") as (handle, created, dir_fd):
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
        handle.close()  # Windows cannot rename an open file.
        output.verify()
        try:
            found = target.lstat() if dir_fd is None else os.stat(target.name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(found.st_mode):
                raise OSError(f"{target.name} is not a regular file")
        if dir_fd is None:
            os.replace(created, target)
        else:
            os.replace(created.name, target.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        # Never name a report that went to a directory moved away meanwhile.
        output.verify()
    return target


def _print_conversion_error(name: str, message: str, code: str = "conversion_error") -> None:
    clean_name = _printable_line(name, stream=sys.stderr)
    clean_message = _printable_line(message, stream=sys.stderr)
    print(f"{clean_name}: {code}: {clean_message}", file=sys.stderr)


_JSON_SUPPRESSED_LOGGERS = ("mailparser", "dead_letter")


@contextmanager
def _suppress_json_logging() -> Iterator[None]:
    """Keep dependency/library logs and Python warnings off stderr during ``--json`` runs."""
    import logging
    import warnings

    saved: list[tuple[logging.Logger, bool]] = []
    handler = logging.NullHandler()
    for name in _JSON_SUPPRESSED_LOGGERS:
        logger = logging.getLogger(name)
        saved.append((logger, logger.propagate))
        logger.addHandler(handler)
        logger.propagate = False
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            yield
        finally:
            for logger, previous_propagate in saved:
                logger.removeHandler(handler)
                logger.propagate = previous_propagate


def _format_json(payload: dict[str, Any]) -> str:
    """Serialize one ``--json`` stdout result."""
    return json.dumps(payload, ensure_ascii=True, allow_nan=False, indent=2, sort_keys=True)


def _print_json(payload: dict[str, Any]) -> None:
    """Print the one stdout result of a ``--json`` run."""
    print(_format_json(payload), flush=True)


def _print_json_error(code: str, hint: str, *, stage: str = "convert") -> None:
    """Print the one stderr error of a ``--json`` run.

    ``hint`` must be fixed text: exception messages can quote paths or email.
    """
    error = {"stage": stage, "error_code": code, "hint": hint}
    print(json.dumps(error, ensure_ascii=True, allow_nan=False, sort_keys=True), file=sys.stderr)


def _print_refusal(args: argparse.Namespace, message: str, *, code: str, hint: str) -> int:
    """Refuse an option combination before any conversion."""
    if args.json:
        _print_json_error(code, hint)
    else:
        print(message, file=sys.stderr)
    return 1


def _print_failure(args: argparse.Namespace, name: str, message: str, *, code: str, hint: str) -> int:
    """Report an error that ends the run; text output keeps the generic code."""
    if args.json:
        _print_json_error(code, hint)
    else:
        _print_conversion_error(name, message)
    return 1


def _json_result(result: ConvertResult, *, input_path: Path, mode: str) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "source": _report_source(result, input_path=input_path, mode=mode),
        # Core keeps a relative --output relative; a caller may run elsewhere.
        "output": None if result.output is None else str(resolve_path(result.output)),
        "success": result.success,
    }
    if not result.success:
        # The code only: result.error can quote email content or paths.
        entry["error_code"] = result.error_code or "conversion_error"
    return entry


def _given_mbox_flags(args: argparse.Namespace) -> list[str]:
    """Name the MBOX and archive options that were explicitly given."""
    given = {
        "--mbox-bundles": args.mbox_bundles,
        "--mbox-resume": args.mbox_resume,
        "--mbox-unescape": args.mbox_unescape is not None,
        "--max-message-mib": args.max_message_mib is not None,
        "--mbox-timeout": args.mbox_timeout is not None,
        "--mbox-memory-mib": args.mbox_memory_mib is not None,
        "--mbox-cpu-seconds": args.mbox_cpu_seconds is not None,
        "--mbox-max-output-mib": args.mbox_max_output_mib is not None,
        "--mbox-workers": args.mbox_workers is not None,
        "--mbox-member": args.mbox_member is not None,
        "--mbox-staging-dir": args.mbox_staging_dir is not None,
    }
    return [flag for flag, is_given in given.items() if is_given]


def _given_pst_flags(args: argparse.Namespace) -> list[str]:
    """Name the PST options that were explicitly given."""
    given = {
        "--bundle": args.bundle,
        "--pst-timeout": args.pst_timeout is not None,
        "--pst-workers": args.pst_workers is not None,
        "--pst-memory-mib": args.pst_memory_mib is not None,
        "--pst-cpu-seconds": args.pst_cpu_seconds is not None,
        "--pst-max-output-mib": args.pst_max_output_mib is not None,
    }
    return [flag for flag, is_given in given.items() if is_given]


def _stdout_conflicts(args: argparse.Namespace) -> list[str]:
    """Name the given options that contradict ``--stdout``."""
    given = {
        "--output": args.output is not None,
        "--delete-eml": args.delete_eml,
        "--report": args.report,
        "--dry-run": args.dry_run,
        "--json": args.json,
        "--input-format": args.input_format is not None,
    }
    return [flag for flag, is_given in given.items() if is_given] + _given_mbox_flags(args) + _given_pst_flags(args)


def _refuse_input_format(args: argparse.Namespace) -> int:
    return _print_refusal(
        args, "--input-format applies only to directory inputs", code="input_format_unsupported",
        hint="Remove --input-format; it applies only to directory inputs.",
    )


def _is_directory_input(path: Path) -> bool:
    """``path.is_dir()``; False for an unusable path, whose error the conversion itself reports."""
    try:
        return path.is_dir()
    except (OSError, ValueError):
        return False


def _outlook_store_suffix(*paths: Path) -> Literal[".ost", ".pst"] | None:
    """The suffix of an Outlook data file, by any of its names; ``.ost`` decides."""
    suffixes = {path.suffix.lower() for path in paths}
    return ".ost" if ".ost" in suffixes else ".pst" if ".pst" in suffixes else None


def _convert_outlook_store(
    args: argparse.Namespace, supplied: Path, input_path: Path, options: ConvertOptions, suffix: str,
) -> int:
    """Convert a ``.pst`` archive, or refuse it or an ``.ost`` file before any worker starts."""
    from dead_letter.backend.pst_cli import refuse_ost, run_pst

    if suffix == ".ost":
        return refuse_ost(args, supplied.name)
    if args.input_format is not None:
        return _refuse_input_format(args)
    if _given_mbox_flags(args):
        return _print_refusal(
            args, "MBOX-specific options are not supported for a .pst archive", code="mbox_options_unsupported",
            hint="Remove the MBOX options; use --bundle and the --pst-... options for a .pst archive.",
        )
    if args.delete_eml:
        return _print_refusal(
            args, "--delete-eml is not supported for .pst; the archive is always preserved",
            code="delete_eml_unsupported", hint="Remove --delete-eml; .pst archives are always preserved.",
        )
    return run_pst(args, supplied, input_path, options)


def _core_is_maildir(path: Path) -> bool:
    from dead_letter.core.maildir import is_maildir
    return is_maildir(path)


def _detect_maildir(path: Path) -> bool:
    """Whether ``path`` is a Maildir; raises OSError when that cannot be told."""
    from dead_letter.core.maildir import detect_maildir
    return detect_maildir(path)


def _refuse_maildir(args: argparse.Namespace, input_path: Path, output: Path) -> int | None:
    """Check a Maildir run before any conversion or write; None when it can start."""
    if args.delete_eml:
        return _print_refusal(
            args, "--delete-eml is not supported for Maildir; the mailbox is always preserved",
            code="delete_eml_unsupported", hint="Remove --delete-eml; Maildir mailboxes are always preserved.",
        )
    from dead_letter.core.maildir import is_inside_maildir
    if is_inside_maildir(output, input_path):
        return _print_refusal(
            args, "--output must be a directory outside the source Maildir", code="output_inside_source",
            hint="Choose an --output directory outside the source Maildir.",
        )
    try:
        unusable = output.exists() and not output.is_dir()
    except OSError:
        unusable = True
    if unusable:
        return _print_refusal(
            args, "--output cannot be used as a directory", code="output_unusable",
            hint="Choose an --output directory that exists or can be created.",
        )
    if not _core_is_maildir(input_path):
        return _print_failure(
            args, input_path.name, f"Expected a Maildir directory containing cur/ and new/: {input_path}",
            code="input_unusable",
            hint="Pass a Maildir directory containing cur/ and new/, or use --input-format eml.",
        )
    return None


def _is_archive_input(path: Path) -> bool:
    """Whether ``path`` is handled as a compressed archive.

    Existing directories keep EML-directory conversion. Missing archive paths
    use the archive error/report path, just as missing plain MBOX paths do.
    """
    archive_suffix = path.suffix.lower() in {".zip", ".tgz", ".gz", ".tar", ".bz2", ".xz", ".7z", ".rar"}
    return archive_suffix and (path_is_file(path) or not path_exists(path))


# Fixed hints for a refused Apple Mail .mbox directory, by error code.
_APPLE_MAIL_HINTS = {
    "apple_mail_ambiguous": (
        "Convert a copy of the inner mbox file renamed to *.mbox, or pass the Messages/ subdirectory "
        "with --output outside the store."
    ),
    "apple_mail_unsafe_package": (
        "Ensure the inner mbox entry is a regular file inside the package, not a symlink or special file."
    ),
    "apple_mail_output_required": "Pass --output DIR pointing outside the Apple Mail .mbox store.",
    "apple_mail_output_inside_source": "Choose an --output directory outside the Apple Mail .mbox package.",
}
_STORE_OUTPUT_HINT = (
    "Choose an --output directory outside the Apple Mail .mbox store, without links at the mirrored subdirectories."
)


def _is_store_output_error(exc: Exception) -> bool:
    from dead_letter.core.apple_mail import AppleMailMboxError, StoreOutputError

    return isinstance(exc, (AppleMailMboxError, StoreOutputError))


def _refuse_mail_store(args: argparse.Namespace, store: Path) -> int | None:
    """Refuse options that could write into or delete from a store of .emlx files."""
    from dead_letter.core.apple_mail import AppleMailMboxError, ensure_output_outside_package, mirrors_into_store

    if _given_mbox_flags(args):
        return _print_refusal(
            args, "MBOX-specific options are not supported for an Apple Mail .mbox store of .emlx files",
            code="mbox_options_unsupported",
            hint="Remove MBOX options; this Apple Mail .mbox directory stores .emlx files and converts in "
                 "directory mode.",
        )
    if args.delete_eml:
        return _print_refusal(
            args, "--delete-eml is not supported for an Apple Mail .mbox store; the mailbox is always preserved",
            code="delete_eml_unsupported",
            hint="Remove --delete-eml; Apple Mail .mbox stores are always preserved.",
        )
    if args.output is None:
        return _print_refusal(
            args, "--output is required for an Apple Mail .mbox store and must point outside the store",
            code="apple_mail_output_required", hint=_APPLE_MAIL_HINTS["apple_mail_output_required"],
        )
    try:
        output = ensure_output_outside_package(
            store, resolve_path(Path(args.output).expanduser()), label="Apple Mail .mbox store",
        )
        if mirrors_into_store(store, output):
            # Output mirrors the store's subdirectories. One that repeats the path
            # from --output to the store would be written back into the store.
            raise AppleMailMboxError(
                "apple_mail_output_inside_source",
                "--output would place mirrored files inside the Apple Mail .mbox store",
            )
    except AppleMailMboxError as exc:
        return _print_refusal(args, str(exc), code=exc.code, hint=_STORE_OUTPUT_HINT)
    return None


def _run_convert(args: argparse.Namespace) -> int:
    if args.stdout and (conflicts := _stdout_conflicts(args)):
        # A usage error like the parser's own: plain text and exit 2, also with --json.
        print(f"--stdout cannot be combined with {', '.join(conflicts)}", file=sys.stderr)
        return 2
    from_stdin = args.input_path == "-"
    if from_stdin and not args.stdout:
        print("stdin input ('-') requires --stdout", file=sys.stderr)
        return 2
    try:
        if from_stdin:
            return _convert_stdin_to_stdout(args)
        if args.stdout:
            return _convert_to_stdout(args)
        if args.json:
            with _suppress_json_logging():
                return _convert_input(args)
        return _convert_input(args)
    except KeyboardInterrupt:
        if args.json:
            _print_json_error("interrupted", "Conversion was interrupted; files already written are kept. Run it again.")
        else:
            name = _STDIN_NAME if from_stdin else Path(args.input_path).name or args.input_path
            _print_conversion_error(name, "conversion interrupted", "interrupted")
        return 130
    except Exception:
        # A traceback can quote email content, so --json callers never get one.
        if not args.json:
            raise
        _print_json_error(
            "convert_failed", "Run again without --json to see the details; files already written are kept.",
        )
        return 1


_STDIN_NAME = "stdin"
_STDIN_SNIFF_BYTES = 1024
# An MBOX "From " line can be longer than the bytes above.
_STDIN_MAX_POSTMARK_BYTES = 65_536
# ZIP (also empty and spanned), gzip, xz, 7z and RAR. None can start a header line.
_ARCHIVE_MAGIC = (
    b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08", b"\x1f\x8b", b"\xfd7zXZ\x00", b"7z\xbc\xaf\x27\x1c", b"Rar!\x1a\x07",
)
# With the start of the first block, or of the end of an empty stream: "BZh" can start a header name.
_BZIP2_RE = re.compile(rb"BZh[1-9](?:1AY&SY|\x17rE8P\x90)")
_TAR_BLOCK_BYTES = 512
_LINE_END_RE = re.compile(rb"[\r\n]")


class _TextStdin:
    """UTF-8 bytes of a stdin that has no binary buffer, read in bounded pieces."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self._pending = b""

    def read(self, size: int) -> bytes | None:
        if not self._pending:
            # A character is at most 4 bytes, so little more than ``size`` is read ahead.
            request = max(1, size // 4)
            chunk = self._stream.read(request)
            if chunk is None:
                return None
            if not isinstance(chunk, str):
                raise OSError(f"text stream must yield str, not {type(chunk).__name__}")
            if len(chunk) > request:
                raise OSError("stream returned more data than requested")
            self._pending = chunk.encode("utf-8", "surrogateescape")
        data, self._pending = self._pending[:size], self._pending[size:]
        return data


class _CheckedStdin:
    """A stdin whose reads give bytes within the requested size or raise OSError."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream

    def read(self, size: int) -> bytes:
        chunk = self._stream.read(size)
        if chunk is None:
            raise OSError("stream returned no data (would block)")
        if not isinstance(chunk, (bytes, bytearray, memoryview)):
            raise OSError(f"stream must yield bytes, not {type(chunk).__name__}")
        if (chunk.nbytes if isinstance(chunk, memoryview) else len(chunk)) > size:
            raise OSError("stream returned more data than requested")
        return bytes(chunk)


class _PrefixedStream:
    """A binary stream whose first bytes were already read."""

    def __init__(self, prefix: bytes, rest: _CheckedStdin) -> None:
        self._prefix = prefix
        self._rest = rest

    def read(self, size: int) -> bytes:
        if not self._prefix:
            return self._rest.read(size)
        data, self._prefix = self._prefix[:size], self._prefix[size:]
        return data


def _open_stdin() -> _CheckedStdin:
    """The binary stream of ``sys.stdin``; raises OSError when it cannot be read."""
    try:
        if sys.stdin is None or getattr(sys.stdin, "closed", False):
            raise OSError("stdin is unavailable")
        buffer = getattr(sys.stdin, "buffer", None)
    except ValueError:
        # A detached text layer raises on every attribute.
        raise OSError("stdin is unavailable") from None
    if buffer is None:
        return _CheckedStdin(_TextStdin(sys.stdin))
    if getattr(buffer, "closed", False):
        raise OSError("stdin is closed")
    return _CheckedStdin(buffer)


def _is_tar_header(block: bytes | bytearray) -> bool:
    """Whether a file starts with a POSIX or GNU tar header; mail text can hold "ustar" but no valid checksum."""
    if len(block) < _TAR_BLOCK_BYTES or block[257:263] not in (b"ustar\x00", b"ustar "):
        return False
    digits = bytes(block[148:156]).strip(b"\x00 ")
    if not digits or digits.strip(b"01234567"):
        return False
    # The checksum field itself counts as eight spaces.
    return int(digits, 8) == sum(block[:148]) + 8 * 32 + sum(block[156:_TAR_BLOCK_BYTES])


def _has_archive_magic(prefix: bytes | bytearray) -> bool:
    return (
        prefix.startswith(_ARCHIVE_MAGIC)
        or _BZIP2_RE.match(prefix) is not None
        or _is_tar_header(prefix)
    )


def _read_stdin_prefix(stream: _CheckedStdin) -> bytes:
    """Read enough of stdin to recognize an MBOX file or an archive, and no more."""
    prefix = bytearray()
    while len(prefix) < _STDIN_SNIFF_BYTES and not _has_archive_magic(prefix):
        chunk = stream.read(_STDIN_SNIFF_BYTES - len(prefix))
        if not chunk:
            return bytes(prefix)
        prefix += chunk
    if prefix.startswith(b"From ") and not _LINE_END_RE.search(prefix):
        while len(prefix) < _STDIN_MAX_POSTMARK_BYTES:
            chunk = stream.read(min(_STDIN_SNIFF_BYTES, _STDIN_MAX_POSTMARK_BYTES - len(prefix)))
            prefix += chunk
            if not chunk or _LINE_END_RE.search(chunk):
                break
    return bytes(prefix)


def _is_mbox_prefix(prefix: bytes) -> bool:
    if not prefix.startswith(b"From "):
        return False
    line = _LINE_END_RE.split(prefix, maxsplit=1)[0]
    if len(line) >= _STDIN_MAX_POSTMARK_BYTES:
        return True  # No header line is this long; the rest of it is not read to find out.
    from dead_letter.core.mbox import _ENVELOPE
    return _ENVELOPE.fullmatch(line) is not None


def _convert_stdin_to_stdout(args: argparse.Namespace) -> int:
    try:
        stream = _open_stdin()
        prefix = _read_stdin_prefix(stream)
    except (OSError, ValueError) as exc:
        _print_conversion_error(_STDIN_NAME, str(exc), "stream_read_error")
        return 1
    if _has_archive_magic(prefix) or _is_mbox_prefix(prefix):
        print("--stdout supports only a single .eml message on stdin, not MBOX or archive inputs", file=sys.stderr)
        return 1
    output = core_convert_stream(
        cast(BinaryIO, _PrefixedStream(prefix, stream)), source_name=_STDIN_NAME, options=_to_core_options(args),
    )
    if not output.success or output.markdown is None:
        _print_conversion_error(
            _STDIN_NAME, output.error or "unknown conversion error", output.error_code or "conversion_error",
        )
        return 1
    return _emit_markdown(_STDIN_NAME, output.markdown)


def _convert_to_stdout(args: argparse.Namespace) -> int:
    try:
        input_path = resolve_user_path(args.input_path, label="input path")
    except ValueError as exc:
        _print_conversion_error(Path(args.input_path).name or args.input_path, str(exc))
        return 1
    try:
        store = _outlook_store_suffix(expand_user_path(args.input_path, label="input path"), input_path)
        if store == ".ost" and not path_is_dir(input_path):
            from dead_letter.backend.pst_cli import refuse_ost
            return refuse_ost(args, input_path.name)
        if store is not None and not path_is_dir(input_path):
            print("--stdout supports only a single .eml, .emlx or .msg file, not a .pst archive", file=sys.stderr)
            return 1
        if input_path.suffix.lower() == ".mbox" or _is_archive_input(input_path):
            print("--stdout supports only a single .eml, .emlx or .msg file, not MBOX or archive inputs", file=sys.stderr)
            return 1
        if path_is_dir(input_path):
            print("--stdout supports only a single .eml, .emlx or .msg file, not a directory", file=sys.stderr)
            return 1
        result, markdown = core_render_markdown(input_path, options=_to_core_options(args))
    except (OSError, ValueError) as exc:
        _print_conversion_error(input_path.name, str(exc))
        return 1
    if not result.success or markdown is None:
        _print_conversion_error(
            input_path.name, result.error or "unknown conversion error", result.error_code or "conversion_error",
        )
        return 1
    return _emit_markdown(input_path.name, markdown)


def _emit_markdown(name: str, markdown: str) -> int:
    """Write the Markdown to stdout; a reader that closed the pipe early is not an error."""
    try:
        _write_stdout(markdown)
    except OSError as exc:
        # Check the fd before _discard_stdout() replaces it with /dev/null.
        # Windows can report a closed pipe as EINVAL.
        is_closed_pipe = isinstance(exc, BrokenPipeError) or (
            sys.platform == "win32" and exc.errno == errno.EINVAL and _stdout_is_pipe()
        )
        _discard_stdout()
        if is_closed_pipe:
            return 0
        _print_conversion_error(name, f"cannot write to stdout: {exc.strerror or exc}")
        return 1
    return 0


def _stdout_is_missing() -> bool:
    """Whether there is no stdout, or it is a closed stream."""
    return sys.stdout is None or getattr(sys.stdout, "closed", False)


def _stdout_is_pipe() -> bool:
    """Whether ``sys.stdout`` is backed by a pipe/FIFO."""
    if sys.stdout is None:
        return False
    try:
        return stat.S_ISFIFO(os.fstat(sys.stdout.fileno()).st_mode)
    except (AttributeError, OSError, ValueError):
        return False


def _write_buffer(buffer: Any, data: bytes) -> None:
    """Write all bytes in ``data`` to a binary stream, failing on closed or stalled streams."""
    if getattr(buffer, "closed", False):
        raise OSError(errno.EBADF, "stdout is closed")
    view = memoryview(data)
    try:
        while view:
            written = buffer.write(view)
            if written is None or written <= 0:
                raise OSError(errno.EAGAIN, "stdout could not accept output")
            view = view[written:]
        buffer.flush()
    except ValueError as exc:
        if getattr(buffer, "closed", False) or "closed" in str(exc).lower():
            raise OSError(errno.EBADF, "stdout is closed") from exc
        raise


def _write_text_stdout(text: str) -> None:
    """Write complete text to ``sys.stdout`` and flush; fail on unavailable, closed, or stalled streams."""
    if _stdout_is_missing():
        raise OSError(errno.EBADF, "stdout is unavailable")
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is not None:
        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        _write_buffer(buffer, text.encode(encoding, "backslashreplace"))
        return
    remaining = text
    try:
        while remaining:
            written = sys.stdout.write(remaining)
            if written is None or written <= 0:
                raise OSError(errno.EAGAIN, "stdout could not accept output")
            remaining = remaining[written:]
        sys.stdout.flush()
    except ValueError as exc:
        if getattr(sys.stdout, "closed", False) or "closed" in str(exc).lower():
            raise OSError(errno.EBADF, "stdout is closed") from exc
        raise


def _write_stdout(text: str) -> None:
    """Write ``text`` as UTF-8 bytes, whatever the locale and without newline translation."""
    if _stdout_is_missing():
        raise OSError(errno.EBADF, "stdout is unavailable")
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is None:
        _write_text_stdout(text)
        return
    _write_buffer(buffer, text.encode("utf-8"))


def _discard_stdout() -> None:
    """Send what stdout still buffers to the null device, so the exit-time flush cannot fail."""
    if sys.stdout is None or sys.stdout is not sys.__stdout__:
        return
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull, sys.stdout.fileno())
        finally:
            os.close(devnull)
    except (AttributeError, OSError, ValueError):
        pass


def _convert_input(args: argparse.Namespace) -> int:
    label = "input path"
    try:
        supplied = expand_user_path(args.input_path, label=label)
        input_path = resolve_user_path(args.input_path, label=label)
        # Later steps expand and resolve these again; check them before any conversion starts.
        for value, label in ((args.output, "--output"), (args.mbox_staging_dir, "--mbox-staging-dir")):
            if value is not None:
                resolve_user_path(value, label=label)
    except ValueError as exc:
        return _print_failure(
            args, Path(args.input_path).name or args.input_path, str(exc),
            code="invalid_path", hint=f"Check the {label}; if it starts with ~ or ~user, write the full path instead.",
        )
    options = _to_core_options(args)
    started_at = monotonic()

    archive_input = _is_archive_input(input_path)
    directory_input = _is_directory_input(input_path)
    store_suffix = None if directory_input else _outlook_store_suffix(supplied, input_path)
    if store_suffix is not None:
        return _convert_outlook_store(args, supplied, input_path, options, store_suffix)
    if _given_pst_flags(args):
        return _print_refusal(
            args, f"{', '.join(_given_pst_flags(args))} can be used only with a .pst archive",
            code="pst_options_unsupported",
            hint="Remove --bundle and the --pst-... options, or pass a .pst archive; MBOX bundles use --mbox-bundles.",
        )
    # A Maildir can itself be named like "export.mbox".
    try:
        maildir_input = directory_input and (
            args.input_format == "maildir" or (args.input_format is None and _detect_maildir(input_path))
        )
    except OSError as exc:
        # Never go on as a plain directory: --delete-eml would then delete from a mailbox.
        return _print_failure(
            args, input_path.name, f"cannot inspect the input directory: {exc.strerror or exc}", code="input_unusable",
            hint="Make the input directory and its cur/ and new/ readable, then run again.",
        )
    # A link named *.mbox gets the same protections whatever its target is called.
    mbox_named = ".mbox" in (supplied.suffix.lower(), input_path.suffix.lower())
    if not directory_input:
        # A directory that could not be inspected before was not checked for a Maildir.
        # End here: an output directory created for it could land in the mailbox.
        unusable = None
        try:
            if path_is_dir(input_path):
                unusable = f"Cannot verify the input directory: {input_path}"
        except OSError as exc:
            # An MBOX import reports an unreadable input itself.
            unusable = None if mbox_named or archive_input else str(exc)
        if unusable is not None:
            return _print_failure(args, input_path.name, unusable, code="input_unusable", hint=_INPUT_HINT)

    mbox_input = (input_path.suffix.lower() == ".mbox" and not maildir_input) or archive_input
    found: AppleMailMboxClassification | None = None
    if mbox_named and not archive_input and not maildir_input and directory_input:
        from dead_letter.core.apple_mail import (
            AppleMailMboxError, SourceReplacedError, StoreOutput, StoreOutputError, classify_apple_mail_mbox,
            ensure_output_outside_package,
        )
        try:
            found = classify_apple_mail_mbox(supplied)
            # From here on, only the directory that was classified.
            input_path = found.package_root
            if found.kind == "ambiguous":
                raise AppleMailMboxError(
                    "apple_mail_ambiguous",
                    "Apple Mail .mbox directory contains both an inner mbox file and .emlx files",
                )
            if found.kind == "export_package":
                if args.input_format is not None:
                    return _refuse_input_format(args)
                ensure_output_outside_package(
                    input_path, found.default_output if args.output is None else Path(args.output).expanduser(),
                )
        except AppleMailMboxError as exc:
            return _print_refusal(args, str(exc), code=exc.code, hint=_APPLE_MAIL_HINTS[exc.code])
        except (OSError, ValueError) as exc:
            return _print_failure(
                args, input_path.name, str(exc), code="input_unusable",
                hint="Make the .mbox directory and everything in it readable, or pass a copy of it.",
            )
        if found.kind == "mail_store":
            if (refused := _refuse_mail_store(args, input_path)) is not None:
                return refused
            assert args.output is not None  # Refused above.
            try:
                with StoreOutput(
                    input_path, args.output, expected_store_identity=found.root_identity,
                ) as store_output:
                    return _convert_messages(args, input_path, options, started_at, store_output=store_output)
            except AppleMailMboxError as exc:
                return _print_refusal(args, str(exc), code=exc.code, hint=_STORE_OUTPUT_HINT)
            except SourceReplacedError as exc:
                return _print_failure(
                    args, input_path.name, str(exc), code="input_unusable",
                    hint="Make the .mbox directory and everything in it readable, or pass a copy of it.",
                )
            except StoreOutputError as exc:
                return _print_failure(
                    args, input_path.name, f"--output cannot be used as a directory: {exc.strerror or exc}",
                    code="output_unusable", hint="Choose an --output directory that exists or can be created.",
                )
        # Only an export package is one MBOX stream. An ordinary directory that
        # happens to end in .mbox converts in directory mode.
        mbox_input = found.kind == "export_package"
    if mbox_input:
        if args.input_format is not None:
            return _refuse_input_format(args)
        if not archive_input and (args.mbox_member is not None or args.mbox_staging_dir is not None):
            return _print_refusal(
                args, "Archive-specific options require a ZIP/TGZ input", code="archive_options_unsupported",
                hint="Remove --mbox-member and --mbox-staging-dir, or pass a .zip, .tgz or .tar.gz input.",
            )
        if args.delete_eml:
            return _print_refusal(
                args, "--delete-eml is not supported for MBOX; the archive is always preserved",
                code="delete_eml_unsupported", hint="Remove --delete-eml; MBOX archives are always preserved.",
            )
        from dead_letter.backend.mbox_cli import run_mbox
        return run_mbox(
            args.input_path if archive_input else input_path, output=args.output, options=options,
            archive_input=archive_input, member=args.mbox_member, staging_dir=args.mbox_staging_dir,
            max_message_mib=64 if args.max_message_mib is None else args.max_message_mib,
            unescape=args.mbox_unescape or "preserve",
            bundles=args.mbox_bundles, timeout_seconds=args.mbox_timeout,
            memory_limit_mib=args.mbox_memory_mib, cpu_seconds=args.mbox_cpu_seconds,
            max_output_mib=args.mbox_max_output_mib,
            workers=1 if args.mbox_workers is None else args.mbox_workers, resume=args.mbox_resume,
            json_output=args.json, preset=args.preset, apple_mail_package=found,
        )
    if _given_mbox_flags(args):
        return _print_refusal(
            args, "MBOX-specific options require a .mbox or ZIP/TGZ input file", code="mbox_options_unsupported",
            hint="Remove the MBOX options, or pass a .mbox, .zip, .tgz or .tar.gz input.",
        )

    if args.input_format is not None and not directory_input:
        return _refuse_input_format(args)

    # Where the notes and the report go; for a Maildir always an explicit directory.
    output: str | Path | None = args.output
    if maildir_input:
        from dead_letter.core.maildir import default_output_root
        output = (
            default_output_root(input_path) if args.output is None else resolve_path(Path(args.output).expanduser())
        )
        refused = _refuse_maildir(args, input_path, output)
        if refused is not None:
            return refused

    if args.delete_eml:
        from dead_letter.core._emlx import is_partial_emlx_path
        if is_partial_emlx_path(input_path) and not path_is_dir(input_path):
            return _print_refusal(
                args, "--delete-eml is not supported for a .partial.emlx file; the source is always preserved",
                code="delete_partial_emlx_unsupported",
                hint="Remove --delete-eml; .partial.emlx files may be incomplete and are always preserved.",
            )
        from dead_letter.core._cfb import is_msg_path
        # A dry run deletes nothing, so it can preview the conversion.
        if not args.dry_run and is_msg_path(input_path) and not path_is_dir(input_path):
            return _print_refusal(
                args, "--delete-eml is not supported for a .msg file; the source is always preserved",
                code="delete_msg_unsupported",
                hint="Remove --delete-eml; .msg files hold more than is converted and are always preserved.",
            )

    return _convert_messages(
        args, input_path, options, started_at,
        maildir_input=maildir_input, directory_input=directory_input, output=output,
        plain_directory=found, file_only=mbox_named and found is None and not maildir_input,
    )


def _convert_messages(
    args: argparse.Namespace, input_path: Path, options: ConvertOptions, started_at: float, *,
    maildir_input: bool = False, directory_input: bool = True, output: str | Path | None = None,
    plain_directory: AppleMailMboxClassification | None = None, file_only: bool = False,
    store_output: StoreOutput | None = None,
) -> int:
    """Convert one message file, Maildir or directory and report the results.

    ``store_output`` is the pinned destination of an Apple Mail store, which is
    never written to or deleted from. ``plain_directory`` is a directory named
    *.mbox that was classified as an ordinary one; only that directory is
    converted, whatever its path leads to by now. With ``file_only`` the input
    was no directory when it was due to be classified, so none is accepted.
    """
    if output is None and not maildir_input:
        output = args.output
    pinned_output: PinnedOutput | None = None
    if output is not None and store_output is None and (options.report or maildir_input):
        # The report goes to the output directory; create it now so an unusable
        # destination is one error line before conversion, not after it.
        try:
            if maildir_input:
                from dead_letter.core.maildir import PinnedOutput
                # The notes and the report share this one, so both go to the same directory.
                pinned_output = PinnedOutput(Path(output), input_path)
                pinned_output.pin(create=options.report)
            else:
                resolve_path(_report_directory(input_path, output)).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return _print_failure(
                args, input_path.name, f"--output cannot be used as a directory: {exc.strerror or exc}",
                code="output_unusable", hint="Choose an --output directory that exists or can be created.",
            )

    mode = "maildir" if maildir_input else "file"
    try:
        if store_output is not None:
            from dead_letter.core.apple_mail import convert_mail_store
            mode = "directory"
            results = convert_mail_store(store_output, options=options)
        elif maildir_input:
            results = core_convert_maildir(
                input_path, output=output, options=options, pinned_output=pinned_output,
            )
        elif plain_directory is not None:
            from dead_letter.core.apple_mail import convert_plain_directory
            mode = "directory"
            results = convert_plain_directory(
                plain_directory.package_root, output=args.output, options=options,
                expected_identity=plain_directory.root_identity,
            )
        elif not file_only and input_path.is_dir():
            if not directory_input:
                # It could not be inspected before, so it was not checked for a Maildir.
                raise OSError(f"Cannot verify the input directory: {input_path}")
            mode = "directory"
            results = core_convert_dir(input_path, output=args.output, options=options)
        else:
            mode = "file"
            results = [core_convert(input_path, output=args.output, options=options)]
    except (OSError, ValueError) as exc:
        if store_output is not None and _is_store_output_error(exc):
            raise  # The caller reports an unusable --output.
        return _print_failure(
            args, input_path.name, str(exc), code="input_unusable", hint=_INPUT_HINT,
        )

    failed = any(not result.success for result in results)
    if not args.json:
        for result in results:
            if not result.success:
                _print_conversion_error(
                    _report_source(result, input_path=input_path, mode=mode),
                    result.error or "unknown conversion error",
                    result.error_code or "conversion_error",
                )
    report_path: Path | None = None
    if options.report:
        try:
            report_path = _write_cli_report(
                input_path=input_path,
                mode=mode,
                output=output,
                options=options,
                results=results,
                duration_ms=int((monotonic() - started_at) * 1000),
                pinned_output=pinned_output,
                store_output=store_output,
            )
        except OSError as exc:
            return _print_failure(
                args, input_path.name, f"cannot write report: {exc.strerror or exc}", code="report_write_failed",
                hint="Make the report directory writable, or omit --report; converted files are kept.",
            )
    if args.json:
        errors = sum(not result.success for result in results)
        written = sum(result.success and result.output is not None for result in results)
        _print_json({
            "schema_version": 1,
            "mode": mode,
            "status": _report_status(results),
            "dry_run": options.dry_run,
            "preset": args.preset,
            "input_path": str(input_path),
            "report_path": None if report_path is None else str(report_path),
            "summary": {
                "total": len(results), "written": written,
                "skipped": len(results) - written - errors, "errors": errors,
            },
            "results": [_json_result(result, input_path=input_path, mode=mode) for result in results],
        })
    return 1 if failed else 0


def _diagnostics_error(args: argparse.Namespace, name: str, message: str, *, code: str, hint: str) -> int:
    """Report the one error of a ``diagnostics`` run; ``hint`` must be fixed text."""
    if args.json:
        _print_json_error(code, hint, stage="diagnostics")
    else:
        _print_conversion_error(name, message, code)
    return 1


def _run_diagnostics(args: argparse.Namespace) -> int:
    name = Path(args.input_path).name or args.input_path
    try:
        if args.json:
            with _suppress_json_logging():
                return _inspect_input(args)
        return _inspect_input(args)
    except KeyboardInterrupt:
        _diagnostics_error(
            args, name, "diagnostics interrupted", code="interrupted", hint="Diagnostics were interrupted; run again.",
        )
        return 130
    except Exception:
        # A traceback can quote email content, so --json callers never get one.
        if not args.json:
            raise
        return _diagnostics_error(
            args, name, "", code="diagnostics_failed", hint="Run again without --json to see the details.",
        )


def _inspect_input(args: argparse.Namespace) -> int:
    try:
        input_path = resolve_user_path(args.input_path, label="input path")
    except ValueError as exc:
        return _diagnostics_error(
            args, Path(args.input_path).name or args.input_path, str(exc), code="invalid_path",
            hint="Check the input path; if it starts with ~ or ~user, write the full path instead.",
        )
    try:
        if path_is_dir(input_path):
            raise ValueError("diagnostics requires a single .eml, .emlx or .msg file, not a directory")
        if _outlook_store_suffix(expand_user_path(args.input_path, label="input path"), input_path) is not None:
            raise ValueError("diagnostics requires a single .eml, .emlx or .msg file, not an Outlook .pst or .ost file")
        if input_path.suffix.lower() == ".mbox" or _is_archive_input(input_path):
            raise ValueError("diagnostics requires a single .eml, .emlx or .msg file")
        result, diagnostics = core_diagnostics(input_path, options=_content_options(args))
    except (OSError, ValueError) as exc:
        return _diagnostics_error(
            args, input_path.name, str(exc), code="input_unusable",
            hint="Pass one readable .eml, .emlx or .msg file; directories, MBOX, PST and archive files are not supported.",
        )
    if not result.success:
        return _diagnostics_error(
            args, input_path.name, result.error or "unknown conversion error",
            code=result.error_code or "conversion_error", hint=_diagnostics_failure_hint(result),
        )
    if diagnostics is None:
        return _diagnostics_error(
            args, input_path.name, "diagnostics are unavailable for this message", code="diagnostics_failed",
            hint="No diagnostics are available for this message.",
        )
    try:
        if args.json:
            _write_stdout(_format_json({
                "schema_version": 1,
                "input_path": str(input_path),
                "preset": args.preset,
                "diagnostics": diagnostics,
            }) + "\n")
        else:
            _write_text_stdout(_format_diagnostics(input_path.name, diagnostics))
    except OSError as exc:
        _discard_stdout()
        return _diagnostics_error(
            args, input_path.name, f"cannot write to stdout: {exc.strerror or exc}",
            code="diagnostics_failed", hint="Could not write diagnostics to stdout.",
        )
    return 0


def _diagnostics_failure_hint(result: BundleResult) -> str:
    if result.error_code in {"emlx_invalid_length", "emlx_truncated"}:
        return "The .emlx file is damaged or incomplete; export or copy it again from Apple Mail."
    if result.error_code in _MSG_FAILURE_HINTS:
        return _MSG_FAILURE_HINTS[result.error_code]
    flags = []
    if result.plain_text_fallback_available:
        flags.append("--allow-fallback-on-html-error")
    if result.html_repair_available:
        flags.append("--allow-html-repair-on-panic")
    if flags:
        return f"The HTML body could not be converted; retry with {' or '.join(flags)}."
    return "The message could not be converted; run again without --json to see the details."


def _printable_line(text: str, *, stream: Any = None) -> str:
    """Collapse whitespace, control and other unprintable characters to single spaces.

    Warning messages, image references and file names can come from the email.
    Characters the target stream encoding lacks are written as backslash escapes.
    """
    line = " ".join("".join(char if char.isprintable() else " " for char in text).split())
    target = sys.stdout if stream is None else stream
    encoding = getattr(target, "encoding", None) or "utf-8"
    return line.encode(encoding, "backslashreplace").decode(encoding)


def _short_reference(reference: str) -> str:
    """Shorten an image reference; a ``data:`` URI can hold the whole image."""
    return reference if len(reference) <= 200 else f"{reference[:200]}..."


def _format_diagnostics(name: str, diagnostics: dict[str, Any]) -> str:
    """Format one line for each field."""
    lines = {"file": name}
    for key in ("state", "selected_body", "segmentation_path", "client_hint", "confidence", "fallback_used"):
        lines[key] = str(diagnostics.get(key) or "none")
    if counts := diagnostics.get("attachments"):
        lines["attachments"] = f"{counts['referenced']} referenced, {counts['retained']} retained"
    if hidden := diagnostics.get("stripped_hidden_text"):
        lines["stripped_hidden_text"] = f"{hidden['count']} ({', '.join(hidden['reasons'])})"
    if images := diagnostics.get("stripped_images"):
        details = "; ".join(
            f"{image['category']}, {image['reason']}: {_short_reference(image['reference'])}" for image in images
        )
        lines["stripped_images"] = f"{len(images)} ({details})"
    lines["warnings"] = "; ".join(
        f"{warning['code']} ({warning['severity']}): {warning['message']}" for warning in diagnostics["warnings"]
    ) or "none"
    return "".join(f"{key}: {_printable_line(value)}\n" for key, value in lines.items())


def _run_watch(args: argparse.Namespace) -> int:
    from dead_letter.backend.watch_cli import run_watch
    return run_watch(args, options=_content_options(args))


def _run_doctor(args: argparse.Namespace) -> int:
    from dead_letter.backend.doctor import run_doctor
    return run_doctor(json_output=args.json)


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]

    # Reject the retired `analyze` subcommand before argparse or implicit convert
    # so filenames, identities, or mistakenly supplied credentials are never echoed.
    if argv and (argv[0] == "analyze" or (len(argv) >= 2 and argv[0] == "--" and argv[1] == "analyze")):
        print(
            "dead-letter: the experimental 'analyze' subcommand was removed; "
            "use 'dead-letter convert - --stdout' or Python convert_bytes() instead "
            "(use 'dead-letter convert analyze' or './analyze' for a path named 'analyze').",
            file=sys.stderr,
        )
        return 2

    # Backward compat: bare path → implicit convert
    if argv and argv[0] not in SUBCOMMANDS and not argv[0].startswith("-"):
        argv = ["convert", *argv]

    with _hide_closed_stdout():
        parser = build_parser()
        args = parser.parse_args(argv)

    if args.command == "convert":
        return _run_convert(args)
    if args.command == "watch":
        return _run_watch(args)
    if args.command == "diagnostics":
        return _run_diagnostics(args)
    if args.command == "doctor":
        return _run_doctor(args)

    with _hide_closed_stdout():
        parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
