"""Internal single-message worker. Not a public command or a security sandbox.

Every worker is launched as a script by file path, so this module's top level
must import only the standard library: lifetime bounds, core-dump limits, and
any resource budgets are applied before any ``dead_letter`` package, MIME
parser or native extension is imported.
"""

from __future__ import annotations

import errno
import json
import math
import os
import sys
from collections.abc import Callable
from pathlib import Path

# Distinct exit statuses read by the parent (mbox_isolation). The parent trusts
# them only together with a matching nonce in the budget control file, so an
# ordinary exit with the same number cannot impersonate a budget outcome.
EXIT_BUDGET_APPLY_FAILED = 3
EXIT_MEMORY_LIMIT = 4
# Storage exhaustion can prevent even a failure receipt from being written.
# Reserve this status for caught errno values, without a control-file write.
EXIT_STORAGE_ERROR = 5
# A POSIX parent sets this to the worker's own wall-clock deadline in seconds
# and holds the write end of a pipe on the worker's stdin (see _bound_lifetime).
LIFETIME_ENV = "DEAD_LETTER_WORKER_LIFETIME"
# macOS setitimer(2) rejects values above 100,000,000 seconds.
_MAX_TIMER_SECONDS = 100_000_000
BUDGET_NAMES = ("memory_mib", "cpu_seconds", "max_output_mib")
BUDGET_STATUS_FILE = "budget-status.json"
NONCE_LENGTH = 32
_OUTCOMES = {EXIT_BUDGET_APPLY_FAILED: "apply_failed", EXIT_MEMORY_LIMIT: "memory_limit"}
_MIB = 1024 * 1024
# Same value as mbox_isolation.MAX_RECEIPT_BYTES, the parent's read limit. Importing
# that module here would load the parent's process-control code in every worker.
MAX_RECEIPT_BYTES = _MIB


def _exception_status(exc: BaseException) -> int:
    if isinstance(exc, OSError) and exc.errno in (
        errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC),
    ):
        return EXIT_STORAGE_ERROR
    return 1


def _parse_budgets(args: list[str]) -> tuple[dict[str, int], str | None]:
    # Parent-generated ``name=value`` pairs only; never derived from email.
    budgets: dict[str, int] = {}
    nonce: str | None = None
    for arg in args:
        name, sep, value = arg.partition("=")
        if name == "nonce" and sep and nonce is None:
            if len(value) != NONCE_LENGTH or not all(c in "0123456789abcdef" for c in value):
                raise ValueError("Invalid worker nonce")
            nonce = value
            continue
        if not sep or name not in BUDGET_NAMES or name in budgets or not (value.isascii() and value.isdigit()):
            raise ValueError("Invalid worker budget argument")
        budgets[name] = int(value)
        if budgets[name] <= 0:
            raise ValueError("Invalid worker budget argument")
    if bool(budgets) != (nonce is not None):
        raise ValueError("Worker budgets and nonce must be supplied together")
    return budgets, nonce


def _limit_pair(requested: tuple[int, int], inherited: tuple[int, int], infinity: int) -> tuple[int, int]:
    """Lower soft and hard limits to the request; never raise an inherited one."""
    return tuple(  # type: ignore[return-value]
        want if have == infinity else min(want, have) for want, have in zip(requested, inherited, strict=True)
    )


def _join_windows_job(nonce: str | None) -> None:
    """Join the parent's already-configured job before importing any package.

    Do not import dead_letter._mbox_windows here: keep worker bootstrap strictly
    standard-library-only before limits are applied. This small bootstrap needs
    only four APIs, and opens the job with assignment rights, not permission to
    change limits.
    """
    if nonce is None or len(nonce) != NONCE_LENGTH or any(c not in "0123456789abcdef" for c in nonce):
        raise ValueError("Invalid worker nonce")
    import ctypes

    api = ctypes.WinDLL("kernel32", use_last_error=True)  # pyright: ignore[reportAttributeAccessIssue]  # Windows only
    handle, boolean, dword = ctypes.c_void_p, ctypes.c_int32, ctypes.c_uint32
    for name, args, result in (
        ("OpenJobObjectW", [dword, boolean, ctypes.c_wchar_p], handle),
        ("AssignProcessToJobObject", [handle, handle], boolean),
        ("GetCurrentProcess", [], handle),
        ("CloseHandle", [handle], boolean),
    ):
        function = getattr(api, name)
        function.argtypes = args
        function.restype = result
    job = api.OpenJobObjectW(0x0001, False, "Local\\dead-letter-" + nonce)
    if not job:
        raise OSError("Could not open worker job")
    try:
        if not api.AssignProcessToJobObject(job, api.GetCurrentProcess()):
            raise OSError("Could not join worker job")
    finally:
        # Keep no child-owned job handle: the parent owns kill-on-close.
        if not api.CloseHandle(job):
            raise OSError("Could not close worker job handle")


def _apply_budgets(budgets: dict[str, int], *, nonce: str | None = None) -> None:
    """Limit this process before it imports parsers or reads the staged EML.

    Applied by the worker itself rather than a ``preexec_fn``, which CPython
    documents as unsafe in threaded parents. Any failure is raised so the parent
    can abort instead of converting without the requested guarantee.
    """
    if not budgets:
        return
    if sys.platform == "win32":
        if budgets.keys() - {"memory_mib", "cpu_seconds"}:
            raise ValueError("Unsupported Windows worker budget")
        _join_windows_job(nonce)
        return
    import resource
    import signal

    for name, value in budgets.items():
        if name == "memory_mib":
            kind, requested = resource.RLIMIT_AS, (value * _MIB, value * _MIB)
        elif name == "cpu_seconds":
            # SIGXCPU at the soft limit terminates by default; the hard limit
            # one second later is the kernel's SIGKILL backstop.
            kind, requested = resource.RLIMIT_CPU, (value, value + 1)
        else:
            # RLIMIT_FSIZE bounds each file this process writes. Python ignores
            # SIGXFSZ at startup; restore the default so an oversized write ends
            # the worker instead of surfacing as an ordinary conversion error.
            # The launch also passes -B; this covers any later import.
            sys.dont_write_bytecode = True
            signal.signal(signal.SIGXFSZ, signal.SIG_DFL)
            kind, requested = resource.RLIMIT_FSIZE, (value * _MIB, value * _MIB)
        limits = _limit_pair(requested, resource.getrlimit(kind), resource.RLIM_INFINITY)
        resource.setrlimit(kind, limits)
        if resource.getrlimit(kind) != limits:
            raise OSError("Worker budget was not applied")


class _MemoryErrorWatch:
    """Record every MemoryError raised in Python frames, even if later caught.

    The EML pipeline deliberately tolerates some failures (for example, an
    undecodable attachment is skipped). Under a memory budget such a recovery
    would silently publish incomplete output, so any observed MemoryError makes
    the whole record a memory-limit outcome. A MemoryError created and handled
    entirely inside native code never reaches a Python frame and is not seen.
    """

    def __init__(self) -> None:
        self.seen = False
        self._tool: int | None = None

    def __enter__(self) -> _MemoryErrorWatch:
        monitoring = sys.monitoring
        for tool in range(6):
            if monitoring.get_tool(tool) is None:
                monitoring.use_tool_id(tool, "dead-letter-memory-watch")
                self._tool = tool
                break
        else:
            raise RuntimeError("No free sys.monitoring tool id")
        monitoring.register_callback(self._tool, monitoring.events.RAISE, self._on_raise)
        monitoring.set_events(self._tool, monitoring.events.RAISE)
        return self

    def _on_raise(self, _code: object, _offset: int, exception: BaseException) -> None:
        # No allocation beyond a bool store: this can run under memory pressure.
        if isinstance(exception, MemoryError):
            self.seen = True

    def __exit__(self, *_exc: object) -> None:
        monitoring = sys.monitoring
        if self._tool is not None:
            monitoring.set_events(self._tool, monitoring.events.NO_EVENTS)
            monitoring.register_callback(self._tool, monitoring.events.RAISE, None)
            monitoring.free_tool_id(self._tool)
            self._tool = None


def _bound_lifetime() -> None:
    """Stop this worker without its parent's help (POSIX parents only).

    The parent enforces the timeout and kills the worker, but a parent that is
    killed cannot. Two parent-independent bounds therefore apply:

    * A real-time timer raises SIGALRM at the deadline. SIGALRM keeps its
      default action, so the kernel ends the process even while native code
      holds the GIL; no Python handler has to run.
    * A daemon thread watches stdin, a pipe whose only write end the parent
      holds, and the parent pid. Every parent exit, SIGKILL included, closes
      the pipe or reparents the worker, and the watcher ends the worker. The
      pid check also covers a process forked by the host that inherits the
      pipe write end and keeps it open (#383). This works on Linux and macOS
      alike, unlike Linux's PR_SET_PDEATHSIG; it runs once the GIL is free,
      and the timer bounds the rest. Note that on macOS attaching a debugger
      with ptrace can reparent the worker and trigger this exit.
    """
    value = os.environ.get(LIFETIME_ENV)
    if value is None or os.name != "posix":
        return
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("Invalid worker lifetime")
    import select
    import signal
    import threading

    # The disposition and mask are inherited across exec: a launching thread
    # may have SIGALRM blocked, which would leave the timer without effect.
    # Unblock it before the watcher thread starts, which inherits this mask.
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})
    signal.setitimer(signal.ITIMER_REAL, min(seconds, _MAX_TIMER_SECONDS))

    parent_pid = os.getppid()

    def watch_parent() -> None:
        while True:
            if os.getppid() != parent_pid:
                os._exit(1)
            try:
                ready, _, _ = select.select([0], [], [], 0.1)
            except (OSError, ValueError):
                ready = [0]
            if not ready:
                continue
            try:
                data = os.read(0, 1)
            except OSError:
                data = b""
            if not data:
                os._exit(1)

    # A small stack keeps the watcher out of a tight address-space budget.
    previous = threading.stack_size(256 * 1024)
    try:
        threading.Thread(target=watch_parent, name="dead-letter-parent-watch", daemon=True).start()
    finally:
        threading.stack_size(previous)


def _disable_core_dumps() -> None:
    # Do this before importing the MIME/native libraries. Best effort: OS crash
    # collectors and externally configured dump services remain host policy.
    if os.name == "posix":
        import resource
        try:
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        except (OSError, ValueError):
            pass


class _MemoryLimit(Exception):
    """A MemoryError was observed during a memory-budgeted conversion."""


def run(request_path: Path, budgets: dict[str, int] | None = None,
        watch: _MemoryErrorWatch | None = None) -> int:
    from dead_letter.core.mbox import MboxRecord
    from dead_letter.core.mbox_import import _convert_record
    from dead_letter.core.report import _sanitize_value
    from dead_letter.core.types import ConvertOptions

    # Only the parent creates requests in a fresh private directory. There are
    # no email-controlled flags, environment expansion, commands, or endpoints.
    request = json.loads(request_path.read_text(encoding="utf-8"))
    fields = request["record"]
    fields["path"] = Path(fields["path"])
    record = MboxRecord(**fields)
    options = ConvertOptions(**request["options"])
    if options.delete_eml:
        raise ValueError("A worker must never delete its input")
    memory_budget = bool(budgets and "memory_mib" in budgets)
    if memory_budget and watch is None:
        raise RuntimeError("A memory budget requires a MemoryError watch")
    result = _convert_record(
        record, Path(request["archive_name"]), request_path.parent / "artifacts", options,
        bundles=request["bundles"], unescape=request["unescape"], archive=request.get("archive"),
        package=request.get("package"),
        # Under a memory budget an allocation failure is a resource-limit
        # outcome for the parent to report, not an ordinary conversion error.
        # Deferred dependency import failures also remain worker failures
        # rather than per-message conversion errors.
        reraise=(MemoryError, ImportError) if memory_budget else (ImportError,),
    )
    if watch is not None and watch.seen:
        raise _MemoryLimit
    # A receipt carries only status/diagnostics, never a serialized MIME object
    # or a path for the parent to follow. Exit without a receipt on oversize.
    receipt = {
        "schema_version": 1, "index": record.index, "sha256": record.sha256,
        "success": result.success, "diagnostics": result.diagnostics,
        "error_code": result.error["code"] if result.error else None,
    }
    raw = json.dumps(_sanitize_value(receipt), ensure_ascii=True, allow_nan=False).encode("utf-8")
    if len(raw) > MAX_RECEIPT_BYTES:
        return 0
    (request_path.parent / "receipt.json").write_bytes(raw)
    return 0


# Handles one request: its path, the applied budgets and the MemoryError watch.
type _RunRequest = Callable[[Path, dict[str, int] | None, _MemoryErrorWatch | None], int]


def _run_budgeted(
    request_path: Path, budgets: dict[str, int], nonce: str, run_request: _RunRequest | None = None,
) -> int:
    # Pre-open the tiny control file and pre-encode both outcomes before any
    # limit exists: signalling later needs no allocation, JSON encoding or new
    # file, and a ~70-byte write cannot reach the >= 1 MiB output budget.
    try:
        fd = os.open(request_path.parent / BUDGET_STATUS_FILE,
                     os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as exc:
        return _exception_status(exc)
    payloads = {
        code: json.dumps({"nonce": nonce, "outcome": outcome}).encode("ascii")
        for code, outcome in _OUTCOMES.items()
    }

    def signal_outcome(code: int) -> int:
        try:
            if os.write(fd, payloads[code]) != len(payloads[code]):
                return 1
        except OSError as exc:
            return _exception_status(exc)
        return code

    watch = _MemoryErrorWatch() if "memory_mib" in budgets else None
    try:
        try:
            _apply_budgets(budgets, nonce=nonce)
            if watch is not None:
                # Detection is part of the memory guarantee: no free monitoring
                # tool id means the budget cannot be honored.
                watch.__enter__()
        except Exception:
            return signal_outcome(EXIT_BUDGET_APPLY_FAILED)
        try:
            return (run_request or run)(request_path, budgets, watch)
        except (MemoryError, _MemoryLimit):
            return signal_outcome(EXIT_MEMORY_LIMIT) if "memory_mib" in budgets else 1
        except KeyboardInterrupt:
            raise
        except BaseException as exc:
            # Unexpected SystemExit cannot impersonate a reserved outcome.
            return _exception_status(exc)
    finally:
        if watch is not None:
            watch.__exit__()
        os.close(fd)


def main(run_request: _RunRequest | None = None) -> int:
    """Apply every limit, then handle the request. ``_pst_worker`` passes its own handler."""
    try:
        _bound_lifetime()
    except (OSError, ValueError):
        return 2
    try:
        if len(sys.argv) < 2:
            return 2
        budgets, nonce = _parse_budgets(sys.argv[2:])
    except ValueError:
        return 2
    _disable_core_dumps()
    if nonce is not None:
        return _run_budgeted(Path(sys.argv[1]), budgets, nonce, run_request)
    try:
        return (run_request or run)(Path(sys.argv[1]), None, None)
    except KeyboardInterrupt:
        raise
    except BaseException as exc:
        # The parent emits only a fixed safe error code; no private traceback.
        return _exception_status(exc)


if __name__ == "__main__":
    raise SystemExit(main())
