"""Opt-in per-record process containment, not an OS security or memory sandbox.

The worker only writes in a private temporary directory. The parent publishes
validated output after a clean exit; neither mail nor MIME objects cross a pipe.
"""

from __future__ import annotations

import errno
import json
import math
import os
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import threading
from collections.abc import Callable, Generator, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from types import FrameType
from typing import TYPE_CHECKING, Any

from dead_letter import _mbox_worker
from dead_letter._mbox_worker import (
    BUDGET_STATUS_FILE, EXIT_BUDGET_APPLY_FAILED, EXIT_MEMORY_LIMIT, EXIT_STORAGE_ERROR, LIFETIME_ENV,
)
from dead_letter.core.mbox import MboxCancelled, _raise_if_cancelled

if TYPE_CHECKING:
    from dead_letter.core.apple_mail import PinnedBundle, StoreOutput
    from dead_letter.core.mbox import MboxRecord, UnescapeMode
    from dead_letter.core.mbox_import import MboxConversion
    from dead_letter.core.types import ConvertOptions

MAX_RECEIPT_BYTES = 1024 * 1024
# Parallel mode runs up to this many fresh workers at once, in barrier batches.
MAX_MBOX_WORKERS = 32
_AUTO_WORKERS = 4
# Stored message bytes of one batch. One record always runs, whatever its size.
DEFAULT_MAX_INFLIGHT_BYTES = 128 * 1024 * 1024
_ERROR_MESSAGES = {
    "mbox_message_timeout": "Message worker exceeded its configured time budget",
    "mbox_worker_crashed": "Message worker exited abnormally; no output published",
    "mbox_worker_invalid_result": "Message worker returned an invalid or oversized result",
    "conversion_error": "Message conversion failed in worker",
    "html_markdown_failed": "HTML-to-Markdown conversion failed in worker",
    "mbox_storage_error": "Message conversion exhausted available storage",
    "mbox_publish_failed": "Completed worker output could not be published",
}
_RESOURCE_MESSAGES = {
    "memory": "Message worker exceeded its memory budget; no output published",
    "cpu": "Message worker exceeded its CPU-time budget; no output published",
    "output": "Message worker exceeded its per-file output budget; no output published",
}

# control -> (Python parameter, CLI flag, worker argument, unit multiplier)
_BUDGET_CONTROLS = {
    "memory": ("memory_limit_mib", "--mbox-memory-mib", "memory_mib", 1024 * 1024),
    "cpu": ("cpu_seconds", "--mbox-cpu-seconds", "cpu_seconds", 1),
    "output": ("max_output_mib", "--mbox-max-output-mib", "max_output_mib", 1024 * 1024),
}
# Decided before any conversion. macOS xnu counts RLIMIT_AS against a baseline
# virtual size of hundreds of GiB, so an absolute memory budget is unavailable
# there. Windows Jobs support committed memory and user-mode CPU, not FSIZE.
_SUPPORTED_BUDGETS = {
    "linux": {"memory", "cpu", "output"}, "darwin": {"cpu", "output"},
    "win32": {"memory", "cpu"},
}
_PLATFORM_NAMES = {"linux": "Linux", "darwin": "macOS", "win32": "Windows"}


class MboxBudgetError(ValueError):
    """A requested worker budget is unsupported or could not be applied."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class WorkerBudgets:
    """Opt-in per-worker resource limits; ``None`` leaves a control unset."""

    memory_limit_mib: int | None = None
    cpu_seconds: int | None = None
    max_output_mib: int | None = None

    def requested(self) -> list[str]:
        return [name for name, (field, *_rest) in _BUDGET_CONTROLS.items() if getattr(self, field) is not None]

    def worker_args(self) -> tuple[str, ...]:
        return tuple(
            f"{arg}={getattr(self, field)}"
            for field, _flag, arg, _unit in _BUDGET_CONTROLS.values() if getattr(self, field) is not None
        )


def validate_budgets(budgets: WorkerBudgets, *, worker_mode: bool) -> None:
    """Reject invalid, worker-less or platform-unsupported budgets before conversion."""
    requested = budgets.requested()
    for control in requested:
        field, flag, _arg, unit = _BUDGET_CONTROLS[control]
        value = getattr(budgets, field)
        maximum = 2**62
        if sys.platform == "win32":
            if control == "cpu":
                unit, maximum = 10_000_000, 2**63 - 1  # signed 100-ns ticks
            elif control == "memory":
                maximum = min(maximum, 2 * sys.maxsize + 1)  # SIZE_T bytes
        if type(value) is not int or value <= 0 or value * unit > maximum:
            raise ValueError(f"MBOX {field} ({flag}) must be a positive integer")
    if requested and not worker_mode:
        raise ValueError("MBOX resource budgets require worker mode (timeout_seconds / --mbox-timeout)")
    supported = _SUPPORTED_BUDGETS.get(sys.platform, set())
    platform = _PLATFORM_NAMES.get(sys.platform, sys.platform)
    for control in requested:
        if control not in supported:
            field, flag, _arg, _unit = _BUDGET_CONTROLS[control]
            raise MboxBudgetError(
                "mbox_budget_unsupported",
                f"the {control} budget ({field} / {flag}) is not available on {platform}",
            )


def resolve_workers(value: int | str, *, worker_mode: bool) -> int:
    """Validate a worker count before conversion and return the effective one."""
    automatic = type(value) is str and value == "auto"
    if not automatic and (type(value) is not int or not 1 <= value <= MAX_MBOX_WORKERS):
        raise ValueError(
            f"MBOX workers (--mbox-workers) must be an integer between 1 and {MAX_MBOX_WORKERS}, or 'auto'"
        )
    # "auto" needs worker mode even on a host where it resolves to one worker.
    if not worker_mode and value != 1:
        raise ValueError(
            "MBOX parallel workers (workers / --mbox-workers) require worker mode (timeout_seconds / --mbox-timeout)"
        )
    return min(_AUTO_WORKERS, max(1, os.cpu_count() or 1)) if automatic else int(value)


def _budget_outcome(workspace: Path, returncode: int, nonce: str) -> str | None:
    """Accept a budget exit status only with a matching control file.

    An ordinary exit (or native ``_exit``) with the same number cannot supply
    the per-launch nonce, so it remains an abnormal worker exit.
    """
    expected = {EXIT_BUDGET_APPLY_FAILED: "apply_failed", EXIT_MEMORY_LIMIT: "memory_limit"}.get(returncode)
    if expected is None:
        return None
    path = workspace / BUDGET_STATUS_FILE
    try:
        _regular(path)
        with path.open("rb") as stream:
            raw = stream.read(4097)
        if len(raw) > 4096:
            return None
        data = json.loads(raw, object_pairs_hook=_json_object)
    except (OSError, ValueError, RecursionError):
        return None
    if (
        isinstance(data, dict) and set(data) == {"nonce", "outcome"}
        and isinstance(data["nonce"], str) and data["nonce"].isascii()
        # compare_digest raises TypeError on non-ASCII str; a malformed file is a crash.
        and secrets.compare_digest(data["nonce"], nonce)
        and data["outcome"] == expected
    ):
        return expected
    return None


def _exceeded_limit(returncode: int, budgets: WorkerBudgets, outcome: str | None = None) -> str | None:
    if budgets.memory_limit_mib is not None and outcome == "memory_limit":
        return "memory"
    xcpu, xfsz = getattr(signal, "SIGXCPU", None), getattr(signal, "SIGXFSZ", None)
    if budgets.cpu_seconds is not None and xcpu is not None and returncode == -xcpu:
        return "cpu"
    if budgets.max_output_mib is not None and xfsz is not None and returncode == -xfsz:
        return "output"
    return None


def validate_timeout(value: float | None) -> None:
    if value is None:
        return
    try:
        valid = type(value) in {int, float} and math.isfinite(value) and value > 0
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError("MBOX timeout must be a finite positive number of seconds")


def _worker_command(request: Path, *budget_args: str) -> list[str]:
    # Run the worker file as a script so lifetime bounds, core-dump limits, and
    # any resource budgets apply before importing dead_letter and its parsers.
    # -I excludes CWD/PYTHONPATH and keeps the script directory off sys.path
    # (the package must be installed in this interpreter, including uv's
    # editable install; do not invoke a shell/uvx). -B disables bytecode writes
    # so imports never write files against an output limit.
    script = str(Path(_mbox_worker.__file__).resolve())
    return [sys.executable, "-I", "-B", script, str(request), *budget_args]


# A POSIX worker ends itself this long after its own timeout (see
# _mbox_worker._bound_lifetime), so the parent's timeout normally acts first.
_WORKER_DEADLINE_MARGIN = 1.0

# Longest single wait for a worker. POSIX holds signals back during each wait
# (see _signals_held), so this also bounds the delay before Ctrl-C takes effect.
_WAIT_SECONDS = 0.1 if os.name == "posix" else 60.0


class _WorkerResourceLimit(Exception):
    """A resource outcome established by the parent, not a child's exit code."""

    def __init__(self, control: str) -> None:
        self.control = control
        super().__init__(control)


@contextmanager
def _signals_held() -> Iterator[None]:
    """Run Python signal handlers after the block instead of inside it (POSIX).

    A handler that raises, as Ctrl-C does, must not interrupt ``subprocess``:
    inside ``Popen()`` the caller never gets the started process, and inside
    ``wait()`` the internal lock can stay held, so that every later ``wait()``
    blocks for ever. Only the main thread runs handlers. A signal repeated within
    the block counts once. Keep the block short.
    """
    held: dict[int, FrameType | None] = {}
    handlers: dict[int, Callable[[int, FrameType | None], Any]] = {}
    holding = True

    def hold(signum: int, frame: FrameType | None) -> None:
        if holding:
            held.setdefault(signum, frame)
        else:  # Still installed because a signal interrupted the restore below.
            handlers[signum](signum, frame)

    def deliver() -> None:
        if held:
            signum = next(iter(held))
            frame = held.pop(signum)
            try:
                # Not raise_signal(): asyncio was already told when it arrived.
                handlers[signum](signum, frame)
            finally:
                deliver()

    if os.name == "posix" and threading.current_thread() is threading.main_thread():
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):  # pyright: ignore[reportAttributeAccessIssue]  # POSIX
            handler = signal.getsignal(signum)
            if callable(handler):
                handlers[signum] = handler
    try:
        for signum in handlers:
            signal.signal(signum, hold)
        yield
    finally:
        holding = False
        try:
            for signum, handler in handlers.items():
                signal.signal(signum, handler)
        finally:
            deliver()


def _run_worker(
    request: Path, timeout: float, budget_args: tuple[str, ...] = (), *,
    cancel_requested: Callable[[], bool] | None = None, command: list[str] | None = None,
) -> int:
    # ``command`` replaces the message worker with another one that applies the
    # same limits. Checked before the job exists: a cancel here needs no handle cleanup.
    _raise_if_cancelled(cancel_requested)
    job = None
    if sys.platform == "win32" and budget_args:
        from dead_letter._mbox_windows import WindowsJob

        try:
            budgets, nonce = _mbox_worker._parse_budgets(list(budget_args))
            assert nonce is not None  # _parse_budgets requires a nonce with any budget
            job = WindowsJob(budgets, nonce)
        except (OSError, ValueError, OverflowError) as exc:
            raise MboxBudgetError(
                "mbox_budget_apply_failed", "could not configure the message worker job; import aborted",
            ) from exc
    process = None
    pending: BaseException | None = None
    # POSIX: the worker's stdin is a pipe whose write end only this process
    # holds, and the worker gets its own deadline, so it stops even if this
    # process is killed. Windows keeps the job object's kill-on-close.
    parent_end = None
    stdin: int = subprocess.DEVNULL
    env = None
    if os.name == "posix":
        stdin, parent_end = os.pipe()
        env = {**os.environ, LIFETIME_ENV: repr(float(timeout) + _WORKER_DEADLINE_MARGIN)}
    try:
        try:
            # DEVNULL avoids unbounded captured logs and leaking private parser errors.
            # A new group/session leaves terminal Ctrl-C handling to the parent.
            with _signals_held():
                process = subprocess.Popen(
                    command or _worker_command(request, *budget_args), cwd=request.parent, env=env,
                    stdin=stdin, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    close_fds=True, start_new_session=os.name == "posix",
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                )
        finally:
            if parent_end is not None:
                os.close(stdin)
        deadline = monotonic() + timeout
        while True:
            _raise_if_cancelled(cancel_requested)
            # Windows waits use bounded integer milliseconds. Chunking avoids
            # overflow for a valid but large budget without imposing a new cap.
            remaining = max(0.0, deadline - monotonic())
            try:
                with _signals_held():
                    returncode = process.wait(
                        timeout=min(remaining, 0.1 if cancel_requested is not None else _WAIT_SECONDS)
                    )
                break
            except subprocess.TimeoutExpired:
                _raise_if_cancelled(cancel_requested)
                if monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(process.args, timeout) from None
        if parent_end is not None and returncode == -signal.SIGALRM:  # pyright: ignore[reportAttributeAccessIssue]  # POSIX
            # The worker's own deadline fired before this loop noticed ours.
            raise subprocess.TimeoutExpired(process.args, timeout)
        if job is not None:
            try:
                if returncode == 0:
                    job.verify_joined()
                exceeded = job.cpu_exceeded(failed=returncode != 0)
            except OSError as exc:
                raise MboxBudgetError(
                    "mbox_budget_apply_failed", "could not read the message worker job; import aborted",
                ) from exc
            if exceeded:
                raise _WorkerResourceLimit("cpu")
        return returncode
    except BaseException as exc:
        pending = exc
        raise
    finally:
        killed = False
        try:
            # Reap even on cancellation or a failed job-state query. Keep the
            # parent-owned job handle until the worker can no longer publish.
            if process is not None:
                try:
                    with _signals_held():
                        if process.poll() is None:
                            # A venv launcher can be the direct child: its interpreter
                            # in the job may outlive this kill, so close() drains it.
                            killed = True
                            process.kill()
                finally:
                    # Signals work here: the kernel may not end the worker at once.
                    process.wait()
        except BaseException as exc:
            pending = exc
            raise
        finally:
            if parent_end is not None:
                os.close(parent_end)
            if job is not None:
                try:
                    job.close(terminate=killed)
                except OSError as exc:
                    error = MboxBudgetError(
                        "mbox_budget_apply_failed", "could not close the message worker job; import aborted",
                    )
                    # An interrupt or cancellation (MboxCancelled included)
                    # already propagating wins; the cleanup failure stays
                    # visible on it as a note. Ordinary exceptions, timeouts
                    # and limits included, do not: an unclosed job leaves the
                    # guarantee unmet.
                    if pending is None or (
                        isinstance(pending, Exception) and not isinstance(pending, MboxCancelled)
                    ):
                        raise error from exc
                    pending.add_note(str(error))


def _regular(path: Path) -> None:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("Expected a regular worker artifact")


def _directory(path: Path) -> None:
    if not stat.S_ISDIR(path.lstat().st_mode) or path.is_junction():
        raise ValueError("Expected a non-linked worker directory")


def _json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate worker receipt field")
        result[key] = value
    return result


def _json_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError("Non-finite worker receipt number")
    return parsed


def _read_receipt(path: Path, record: MboxRecord) -> dict[str, Any]:
    _regular(path)
    with path.open("rb") as stream:
        raw = stream.read(MAX_RECEIPT_BYTES + 1)
    if len(raw) > MAX_RECEIPT_BYTES:
        raise ValueError("Oversized worker receipt")
    data = json.loads(raw, object_pairs_hook=_json_object, parse_float=_json_float, parse_constant=_json_float)
    if not isinstance(data, dict) or set(data) != {
        "schema_version", "index", "sha256", "success", "diagnostics", "error_code",
    }:
        raise ValueError("Invalid worker receipt fields")
    if (
        type(data["schema_version"]) is not int or data["schema_version"] != 1
        or type(data["index"]) is not int or data["index"] != record.index
        or data["sha256"] != record.sha256 or type(data["success"]) is not bool
        or (data["diagnostics"] is not None and not isinstance(data["diagnostics"], dict))
    ):
        raise ValueError("Invalid worker receipt types or identity")
    code = data["error_code"]
    if data["success"]:
        if code is not None:
            raise ValueError("Successful worker receipt has an error")
    elif code not in ("conversion_error", "html_markdown_failed", "mbox_storage_error"):
        raise ValueError("Invalid worker error code")
    return data


def _publish(staged: Path, root: Path, *, bundles: bool, pinned_output: StoreOutput | None = None) -> Path:
    from dead_letter.core._pipeline import _collision_safe_bundle_dir, _open_collision_safe_output

    # Never use a path supplied in a receipt. Validate the bounded-depth bundle
    # layout, including links/special files, before creating a final output.
    attachments: list[Path] = []
    if bundles:
        _directory(staged)
        if {p.name for p in staged.iterdir()} - {"message.md", "source.eml", "attachments"}:
            raise ValueError("Unexpected worker bundle member")
        for name in ("message.md", "source.eml"):
            _regular(staged / name)
        if (staged / "attachments").exists() or (staged / "attachments").is_symlink():
            _directory(staged / "attachments")
            attachments = list((staged / "attachments").iterdir())
            for attachment in attachments:
                _regular(attachment)
    else:
        _regular(staged)
    if pinned_output is not None:
        if not bundles:
            with staged.open("r", encoding="utf-8") as source:
                return pinned_output.publish_note(
                    staged.name, lambda handle: shutil.copyfileobj(source, handle, length=64 * 1024), directory=root,
                )

        def fill(bundle: PinnedBundle) -> None:
            for name in ("message.md", "source.eml"):
                bundle.copy(staged / name, name)
            for attachment in attachments:
                bundle.copy_attachment(attachment)

        return pinned_output.publish_bundle(staged.name, fill, directory=root) / "message.md"
    created: Path | None = None
    try:
        if bundles:
            created = _collision_safe_bundle_dir(root / staged.name)
            for name in ("message.md", "source.eml"):
                shutil.copyfile(staged / name, created / name)
            if attachments:
                (created / "attachments").mkdir()
                for attachment in attachments:
                    shutil.copyfile(attachment, created / "attachments" / attachment.name)
            return (created / "message.md").resolve()
        handle, created = _open_collision_safe_output(root / staged.name)
        with handle, staged.open("r", encoding="utf-8") as source:
            shutil.copyfileobj(source, handle, length=64 * 1024)
        return created.resolve()
    except BaseException:
        if created is not None:
            if bundles:
                shutil.rmtree(created, ignore_errors=True)
            else:
                try:
                    created.unlink(missing_ok=True)
                except OSError:
                    pass
        raise


_WORKSPACE_RELEASE_SECONDS = 5.0


@contextmanager
def _private_workspace(prefix: str = "dead-letter-worker-") -> Iterator[str]:
    """Yield a worker workspace that is removed even after a Windows kill.

    A killed venv launcher's interpreter dies asynchronously, and one that has
    not yet joined the job is invisible to the job drain. Until it exits, its
    working directory and open files lock the workspace (WinError 32), so the
    removal is retried for a bounded time before failing as before.
    """
    directory = TemporaryDirectory(prefix=prefix)
    active: BaseException | None = None
    try:
        yield directory.name
    except BaseException as exc:
        active = exc
        raise
    finally:
        deadline = monotonic() + _WORKSPACE_RELEASE_SECONDS
        while True:
            try:
                # Defer handled POSIX signals across cleanup so Ctrl-C does not
                # interrupt rmtree after TemporaryDirectory detaches its finalizer.
                with _signals_held():
                    directory.cleanup()
                break
            except OSError as exc:
                if isinstance(exc, PermissionError) and sys.platform == "win32" and monotonic() < deadline:
                    sleep(0.05)
                    continue
                if active is None:
                    raise
                note = (
                    "A private message staging workspace could not be removed"
                    if prefix == "dead-letter-mbox-"
                    else "A private message worker workspace could not be removed"
                )
                _add_unique_note(active, note)
                if isinstance(active, GeneratorExit):
                    raise RuntimeError(note) from None
                break


def _unlink_staged(path: Path | None) -> None:
    """Remove one staged EML, waiting like ``_private_workspace`` on Windows."""
    if path is None:
        return
    deadline = monotonic() + _WORKSPACE_RELEASE_SECONDS
    while True:
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError:
            if sys.platform != "win32" or monotonic() >= deadline:
                raise
            sleep(0.05)


@dataclass(frozen=True, slots=True)
class _WorkerJob:
    """Everything one worker run needs; none of it chosen by email content."""

    record: MboxRecord
    source: Path
    options: ConvertOptions
    bundles: bool
    unescape: UnescapeMode
    timeout: float
    budgets: WorkerBudgets | None = None
    archive: dict[str, Any] | None = None
    package: str | None = None


@dataclass(slots=True)
class _WorkerRunResult:
    """A finished worker run: a failed record, an error, or unpublished output.

    ``conversion`` is the record's result so far, without an output path.
    ``workspace`` is open only for a success that still has to be published.
    ``error`` ends the import at this record; only a batch fills it in.
    """

    job: _WorkerJob
    conversion: MboxConversion | None = None
    workspace: ExitStack = field(default_factory=ExitStack)
    staged_artifact_path: Path | None = None
    error: Exception | None = None


def _prepare_and_run_worker(
    job: _WorkerJob, *, cancel_requested: Callable[[], bool] | None = None,
) -> _WorkerRunResult:
    """Run one worker and validate its receipt, without publishing anything."""
    from dead_letter.core.mbox_import import MboxConversion

    record, source, archive, timeout = job.record, job.source, job.archive, job.timeout
    validate_timeout(timeout)
    _raise_if_cancelled(cancel_requested)
    locator = f"{source.name}#message-{record.index:08d}"
    provenance = {**record.provenance(source), "unescape": job.unescape}

    if archive is not None:
        provenance["archive"] = archive["container_basename"]
        provenance["container"] = dict(archive)
    if job.package is not None:
        provenance["package"] = job.package

    budgets = job.budgets or WorkerBudgets()

    def failed(code: str, message: str | None = None) -> _WorkerRunResult:
        return _WorkerRunResult(job, MboxConversion(locator, None, False, provenance, error={
            "code": code, "stage": "worker", "message": message or _ERROR_MESSAGES[code],
        }))

    with ExitStack() as stack:
        workspace = Path(stack.enter_context(_private_workspace()))
        request = workspace / "request.json"
        record_data = asdict(record)
        record_data["path"] = str(record.path)
        request.write_text(json.dumps({
            "record": record_data, "archive_name": source.name, "archive": archive,
            "options": asdict(job.options), "bundles": job.bundles, "unescape": job.unescape,
            **({} if job.package is None else {"package": job.package}),
        }, ensure_ascii=True), encoding="utf-8")
        try:
            # Without budgets, pass no budget arguments or nonce.
            nonce = secrets.token_hex(16)
            budget_args = (*budgets.worker_args(), f"nonce={nonce}") if budgets.requested() else ()
            if cancel_requested is not None:
                returncode = _run_worker(request, timeout, budget_args, cancel_requested=cancel_requested)
            elif budget_args:
                returncode = _run_worker(request, timeout, budget_args)
            else:
                returncode = _run_worker(request, timeout)
        except subprocess.TimeoutExpired:
            return failed("mbox_message_timeout")
        except _WorkerResourceLimit as exc:
            return failed("mbox_message_resource_limit", _RESOURCE_MESSAGES[exc.control])
        # Launch failures propagate as archive errors rather than trying to start
        # an unavailable interpreter once for every remaining message. So does a
        # requested budget the worker could not apply: the guarantee is unmet.
        outcome = _budget_outcome(workspace, returncode, nonce) if budget_args else None
        if outcome == "apply_failed":
            raise MboxBudgetError(
                "mbox_budget_apply_failed",
                "a message worker could not apply the requested resource budgets; import aborted",
            )
        limit = _exceeded_limit(returncode, budgets, outcome)
        if limit is not None:
            # Withheld exactly like a timeout: the private workspace, including
            # any partial artifact, is discarded without publication.
            return failed("mbox_message_resource_limit", _RESOURCE_MESSAGES[limit])
        if returncode == EXIT_STORAGE_ERROR:
            return failed("mbox_storage_error")
        if returncode != 0:
            return failed("mbox_worker_crashed")
        try:
            data = _read_receipt(workspace / "receipt.json", record)
        except (OSError, ValueError, RecursionError):
            return failed("mbox_worker_invalid_result")
        if not data["success"]:
            return failed(data["error_code"])
        stem = f"{record.index:08d}-{record.sha256[:16]}"
        return _WorkerRunResult(
            job, MboxConversion(locator, None, True, provenance, data["diagnostics"]),
            workspace=stack.pop_all(),
            staged_artifact_path=workspace / "artifacts" / (stem if job.bundles else f"{stem}.md"),
        )


def _publish_worker_result(
    result: _WorkerRunResult, root: Path, *, cancel_requested: Callable[[], bool] | None = None,
    pinned_output: StoreOutput | None = None,
) -> MboxConversion:
    """Publish a validated success below ``root`` and remove its workspace.

    With ``pinned_output``, ``root`` is that directory or one below it, and is
    only written through it. Failed records pass through. Runs on the thread that consumes the import.
    """
    conversion, staged = result.conversion, result.staged_artifact_path
    assert conversion is not None
    if staged is None:
        return conversion
    with result.workspace:
        # A cancelled successful worker must not publish a new partial result.
        # Once publication starts, let it finish and yield its result so caller
        # reports cannot omit a completed artifact.
        _raise_if_cancelled(cancel_requested)
        if not result.job.options.dry_run:
            try:
                _directory(staged.parent)
                pinned: dict[str, Any] = {} if pinned_output is None else {"pinned_output": pinned_output}
                conversion.output = _publish(staged, root, bundles=result.job.bundles, **pinned)
            except (OSError, ValueError, RuntimeError):
                conversion.success, conversion.diagnostics = False, None
                conversion.error = {
                    "code": "mbox_publish_failed", "stage": "worker",
                    "message": _ERROR_MESSAGES["mbox_publish_failed"],
                }
        return conversion


def convert_record_isolated(
    record: MboxRecord, source: Path, root: Path, options: ConvertOptions, *,
    bundles: bool, unescape: UnescapeMode, timeout: float, budgets: WorkerBudgets | None = None,
    archive: dict[str, Any] | None = None, package: str | None = None,
    cancel_requested: Callable[[], bool] | None = None, pinned_output: StoreOutput | None = None,
) -> MboxConversion:
    job = _WorkerJob(record, source, options, bundles, unescape, timeout, budgets, archive, package)
    return _publish_worker_result(
        _prepare_and_run_worker(job, cancel_requested=cancel_requested), root, cancel_requested=cancel_requested,
        pinned_output=pinned_output,
    )


# Longest wait between two looks at cancel_requested while a batch runs.
_BATCH_POLL_SECONDS = 0.05


@dataclass(slots=True)
class _WorkerSlot:
    """One supervisor thread. Plain flags: an interrupted lock could deadlock a batch."""

    job: _WorkerJob
    cancelled: bool = False
    started: bool = False
    finished: bool = False
    result: _WorkerRunResult | None = None
    # Set instead of a result when the whole batch has to stop.
    abort: BaseException | None = None
    cleanup_notes: list[str] = field(default_factory=list)
    thread: threading.Thread | None = None


def _add_unique_note(target: BaseException, note: str) -> None:
    if note not in getattr(target, "__notes__", ()):
        target.add_note(note)


def _attach_slot_notes(target: BaseException, slots: list[_WorkerSlot]) -> None:
    """Preserve sanitized supervisor cleanup notes on the propagating exception."""
    for slot in slots:
        for note in slot.cleanup_notes:
            _add_unique_note(target, note)


def _slot_started(slot: _WorkerSlot) -> bool:
    thread = slot.thread
    return thread is not None and (slot.started or thread.ident is not None or thread.is_alive())


def _join_slot(slot: _WorkerSlot) -> None:
    """Wait one bounded slice for ``slot`` without interrupting Thread.join.

    CPython 3.12's Thread.join() can mark a still-running thread as stopped if a
    signal raises KeyboardInterrupt during the wait. Holding handled signals
    across each short join slice and requiring ``slot.finished`` closes that race.
    """
    if not _slot_started(slot) or slot.thread is None:
        return
    with _signals_held():
        if slot.thread.is_alive():
            slot.thread.join(_BATCH_POLL_SECONDS)
        elif not slot.finished:
            sleep(0.01)


def _slot_running(slot: _WorkerSlot) -> bool:
    return _slot_started(slot) and slot.thread is not None and (not slot.finished or slot.thread.is_alive())


def _stop_slots(slots: list[_WorkerSlot]) -> BaseException | None:
    """Stop every supervisor and wait for it, even if Ctrl-C is pressed again.

    Returns the first exception a signal handler raised meanwhile.
    """
    interrupt: BaseException | None = None
    while True:
        try:
            for slot in slots:
                slot.cancelled = True
            for slot in slots:
                while _slot_running(slot):
                    _join_slot(slot)
            return interrupt
        except BaseException as exc:
            # Keep waiting: each supervisor ends once its worker is reaped.
            interrupt = interrupt or exc


def _discard_runs(runs: list[_WorkerRunResult], pending: BaseException) -> None:
    """Remove unpublished workspaces; ``pending`` stays the reported failure.

    Only an interrupt during the removal replaces it, and only after every
    workspace was attempted. On explicit iterator closure (GeneratorExit), a
    persistent cleanup failure is raised as a sanitized RuntimeError instead of
    being silently discarded with GeneratorExit.
    """
    interrupt: BaseException | None = None
    cleanup_failed = False
    for run in runs:
        try:
            run.workspace.close()
        except BaseException as exc:
            cleanup_failed = True
            pending.add_note("A private message worker workspace could not be removed")
            if not isinstance(exc, Exception):
                interrupt = interrupt or exc
    if interrupt is not None and isinstance(pending, (Exception, GeneratorExit)):
        raise interrupt
    if cleanup_failed and isinstance(pending, GeneratorExit):
        raise RuntimeError("A private message worker workspace could not be removed") from None


def _run_worker_batch(
    jobs: list[_WorkerJob], *, cancel_requested: Callable[[], bool] | None = None,
) -> list[_WorkerRunResult]:
    """Run one fresh worker per job at the same time and wait for all of them.

    Results are in job order, with nothing published. An archive-fatal error is
    the last result: workers after it are stopped and their output is discarded,
    while earlier ones finish. Cancellation or an interrupt stops every worker.
    Either way no worker or supervisor thread is alive when this ends.
    """
    if len(jobs) == 1:
        try:
            return [_prepare_and_run_worker(jobs[0], cancel_requested=cancel_requested)]
        except MboxCancelled:
            raise
        except Exception as exc:
            return [_WorkerRunResult(jobs[0], error=exc)]

    slots = [_WorkerSlot(job) for job in jobs]

    def stop_after(position: int) -> None:
        for later in slots[position + 1:]:
            later.cancelled = True

    def supervise(position: int) -> None:
        slot = slots[position]
        slot.started = True
        try:
            slot.result = _prepare_and_run_worker(
                slot.job,
                cancel_requested=lambda: slot.cancelled or (cancel_requested is not None and cancel_requested()),
            )
        except BaseException as exc:
            notes = getattr(exc, "__notes__", ())
            if notes:
                slot.cleanup_notes.extend(str(note) for note in notes)
            if isinstance(exc, Exception) and not isinstance(exc, MboxCancelled):
                slot.result = _WorkerRunResult(slot.job, error=exc)
                stop_after(position)
            elif not slot.cancelled:  # Otherwise this is only the requested stop.
                slot.abort = exc
                stop_after(-1)
        finally:
            slot.finished = True

    try:
        # An interrupt inside Thread.start() could hide a started thread.
        with _signals_held():
            for position, slot in enumerate(slots):
                slot.thread = threading.Thread(
                    target=supervise, args=(position,), name=f"dead-letter-worker-{slot.job.record.index}",
                )
                try:
                    slot.thread.start()
                    slot.started = True
                except RuntimeError:
                    # Like a worker that cannot be launched: fatal at this record.
                    slot.result = _WorkerRunResult(slot.job, error=OSError(
                        errno.EAGAIN, "Could not start a message worker supervisor",
                    ))
                    stop_after(position)
                    break
        for slot in slots:
            while _slot_running(slot):
                _join_slot(slot)
                _raise_if_cancelled(cancel_requested)
        for slot in slots:
            if slot.abort is not None:
                _attach_slot_notes(slot.abort, slots)
                raise slot.abort
        runs: list[_WorkerRunResult] = []
        for slot in slots:
            # Only a fatal result leaves later slots without one.
            assert slot.result is not None
            runs.append(slot.result)
            if slot.result.error is not None:
                _attach_slot_notes(slot.result.error, slots)
                _discard_runs([later.result for later in slots[len(runs):] if later.result], slot.result.error)
                break
        return runs
    except BaseException as exc:
        interrupt = _stop_slots(slots)
        target = interrupt if (interrupt is not None and isinstance(exc, Exception)) else exc
        _attach_slot_notes(target, slots)
        _discard_runs([slot.result for slot in slots if slot.result], target)
        if target is interrupt:
            assert interrupt is not None
            raise interrupt
        raise


@dataclass(slots=True)
class _BatchItem:
    """One record's place in a batch. Both callbacks run on the consuming thread.

    ``begin`` runs in archive order when the batch is dispatched. ``finish``
    makes the record's result immediately before that result is yielded, so a
    caller that stops early leaves later records unpublished.
    ``already_published`` marks a recovered record whose publication already
    committed during planning so it is yielded before the next cancel poll.
    """

    finish: Callable[[_WorkerRunResult | None], MboxConversion]
    job: _WorkerJob | None = None
    begin: Callable[[], None] | None = None
    already_published: bool = False


# (record, materialize) as framed, whether no earlier record is waiting, and
# whether the batch has room for its bytes. None: settle earlier records first.
_BatchPlan = Callable[[Any, "Callable[[], Path] | None", bool, bool], "_BatchItem | None"]


def _convert_in_batches(
    frames: Iterator[tuple[MboxRecord, Callable[[], Path] | None]], plan: _BatchPlan, *,
    workers: int, cancel_requested: Callable[[], bool] | None = None,
    check_source: Callable[[], None] | None = None,
) -> Generator[MboxConversion, None, None]:
    """Convert framed records in barrier batches of up to ``workers`` workers.

    Results, and the error that ends an import, come in the order a serial import
    gives them: an error found while a batch fills waits until the records before
    it are yielded. No worker runs while the caller holds a result.
    """
    # Also bounds records that need no worker, such as empty ones.
    max_items = max(workers * 4, 16)
    held: tuple[MboxRecord, Callable[[], Path] | None] | None = None
    deferred: Exception | None = None
    finished = False
    while not finished:
        items: list[_BatchItem] = []
        running = inflight = 0
        while running < workers and len(items) < max_items:
            _raise_if_cancelled(cancel_requested)
            try:
                if held is None:
                    held = next(frames, None)
                if held is None:
                    finished = True
                    break
                record, materialize = held
                size = record.end_offset - record.message_offset
                fits = not running or inflight + size <= DEFAULT_MAX_INFLIGHT_BYTES
                item = plan(record, materialize, not items, fits)
            except MboxCancelled:
                raise
            except Exception as exc:
                deferred, finished = exc, True
                break
            if item is None:
                # Keep it framed, without advancing, so it can still be staged.
                assert items, "A record can only wait for earlier ones"
                break
            held = None
            items.append(item)
            if item.job is not None:
                running += 1
                inflight += size
            elif not running:
                break  # Nothing to wait for: yield it at once.
        for position, item in enumerate(items):
            try:
                if item.begin is not None:
                    item.begin()
            except Exception as exc:
                deferred, finished = exc, True
                del items[position:]
                break
        jobs = [item.job for item in items if item.job is not None]
        runs: list[_WorkerRunResult] = []
        try:
            unlink_error: OSError | None = None
            try:
                if jobs:
                    runs = _run_worker_batch(jobs, cancel_requested=cancel_requested)
            except BaseException as exc:
                for job in jobs:
                    try:
                        _unlink_staged(job.record.path)
                    except OSError:
                        _add_unique_note(exc, "A private staged message file could not be removed")
                raise
            for job in jobs:
                try:
                    _unlink_staged(job.record.path)
                except OSError as exc:
                    if unlink_error is None:
                        unlink_error = exc
            if unlink_error is not None:
                fatal = next((run.error for run in runs if run.error is not None), None)
                if fatal is not None:
                    _add_unique_note(fatal, "A private staged message file could not be removed")
                    raise fatal
                raise unlink_error
            completed = iter(runs)
            for item in items:
                if not item.already_published:
                    _raise_if_cancelled(cancel_requested)
                run = next(completed) if item.job is not None else None
                if run is not None and run.error is not None:
                    raise run.error
                if check_source is not None and not item.already_published:
                    check_source()
                yield item.finish(run)
        except BaseException as exc:
            _discard_runs(runs, exc)
            raise
    if deferred is not None:
        raise deferred
    if check_source is not None:
        check_source()
