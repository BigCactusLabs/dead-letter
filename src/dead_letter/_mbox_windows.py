"""Parent-owned Windows Job Object for one budgeted MBOX worker.

Only the standard library is used. The worker joins by a per-launch name before
importing parsers; the parent keeps the handle until the worker has been reaped
and, after a kill, until the job has drained or a bounded wait has expired.
These resource controls are not a security sandbox.
"""

from __future__ import annotations

import ctypes
from time import monotonic, sleep
from typing import cast

# Windows uses LLP64 even on 64-bit hosts. Explicit widths also let the ABI
# contract tests run on POSIX, where ctypes.c_ulong can be eight bytes.
_DWORD = ctypes.c_uint32
_BOOL = ctypes.c_int32
_HANDLE = ctypes.c_void_p
_SIZE_T = ctypes.c_size_t
_TICKS_PER_SECOND = 10_000_000
_BASIC_ACCOUNTING_INFORMATION = 1
_EXTENDED_LIMIT_INFORMATION = 9
_JOB_TIME = 0x00000004
_ACTIVE_PROCESS = 0x00000008
_PROCESS_MEMORY = 0x00000100
_KILL_ON_JOB_CLOSE = 0x00002000
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 258
_ERROR_ALREADY_EXISTS = 183
# Bounded wait for a terminated job to report no active process. Termination
# is asynchronous; past the bound the handle is closed anyway (kill-on-close).
_DRAIN_SECONDS = 5.0
_DRAIN_INTERVAL = 0.01


class _BasicAccounting(ctypes.Structure):
    _fields_ = [
        ("TotalUserTime", ctypes.c_int64),
        ("TotalKernelTime", ctypes.c_int64),
        ("ThisPeriodTotalUserTime", ctypes.c_int64),
        ("ThisPeriodTotalKernelTime", ctypes.c_int64),
        ("TotalPageFaultCount", _DWORD),
        ("TotalProcesses", _DWORD),
        ("ActiveProcesses", _DWORD),
        ("TotalTerminatedProcesses", _DWORD),
    ]


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", _DWORD),
        ("MinimumWorkingSetSize", _SIZE_T),
        ("MaximumWorkingSetSize", _SIZE_T),
        ("ActiveProcessLimit", _DWORD),
        ("Affinity", _SIZE_T),
        ("PriorityClass", _DWORD),
        ("SchedulingClass", _DWORD),
    ]


class _IOCounters(ctypes.Structure):
    _fields_ = [
        (name, ctypes.c_uint64)
        for name in (
            "ReadOperationCount",
            "WriteOperationCount",
            "OtherOperationCount",
            "ReadTransferCount",
            "WriteTransferCount",
            "OtherTransferCount",
        )
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimits),
        ("IoInfo", _IOCounters),
        ("ProcessMemoryLimit", _SIZE_T),
        ("JobMemoryLimit", _SIZE_T),
        ("PeakProcessMemoryUsed", _SIZE_T),
        ("PeakJobMemoryUsed", _SIZE_T),
    ]


def _kernel32():
    api = ctypes.WinDLL("kernel32", use_last_error=True)  # pyright: ignore[reportAttributeAccessIssue]  # Windows only
    for name, args, result in (
        ("CreateJobObjectW", [ctypes.c_void_p, ctypes.c_wchar_p], _HANDLE),
        (
            "SetInformationJobObject",
            [_HANDLE, ctypes.c_int, ctypes.c_void_p, _DWORD],
            _BOOL,
        ),
        (
            "QueryInformationJobObject",
            [_HANDLE, ctypes.c_int, ctypes.c_void_p, _DWORD, ctypes.POINTER(_DWORD)],
            _BOOL,
        ),
        ("WaitForSingleObject", [_HANDLE, _DWORD], _DWORD),
        ("TerminateJobObject", [_HANDLE, _DWORD], _BOOL),
        ("CloseHandle", [_HANDLE], _BOOL),
    ):
        function = getattr(api, name)
        function.argtypes = args
        function.restype = result
    return api


def job_name(nonce: str) -> str:
    if len(nonce) != 32 or any(c not in "0123456789abcdef" for c in nonce):
        raise ValueError("Invalid worker nonce")
    return "Local\\dead-letter-" + nonce


def _limits(budgets: dict[str, int]) -> _ExtendedLimits:
    if not budgets or budgets.keys() - {"memory_mib", "cpu_seconds"}:
        raise ValueError("Unsupported Windows worker budget")
    limits = _ExtendedLimits()
    basic = limits.BasicLimitInformation
    basic.LimitFlags = _KILL_ON_JOB_CLOSE | _ACTIVE_PROCESS
    basic.ActiveProcessLimit = 1
    for name, value in budgets.items():
        unit = _TICKS_PER_SECOND if name == "cpu_seconds" else 1024 * 1024
        maximum = (
            2**63 - 1
            if name == "cpu_seconds"
            else 2 ** (8 * ctypes.sizeof(_SIZE_T)) - 1
        )
        if type(value) is not int or value <= 0 or value * unit > maximum:
            raise ValueError("Invalid Windows worker budget")
        if name == "cpu_seconds":
            basic.LimitFlags |= _JOB_TIME
            basic.PerJobUserTimeLimit = value * unit
        else:
            basic.LimitFlags |= _PROCESS_MEMORY
            limits.ProcessMemoryLimit = value * unit
    return limits


class WindowsJob:
    """Own a fresh job; failed setup never starts an unenforced worker."""

    def __init__(self, budgets: dict[str, int], nonce: str) -> None:
        requested = _limits(budgets)
        name = job_name(nonce)
        self._api = _kernel32()
        self._handle = None
        self._cpu_limit = requested.BasicLimitInformation.PerJobUserTimeLimit
        ctypes.set_last_error(0)  # pyright: ignore[reportAttributeAccessIssue]  # Windows only
        self._handle = self._api.CreateJobObjectW(None, name)
        error = ctypes.get_last_error()  # pyright: ignore[reportAttributeAccessIssue]  # Windows only
        if not self._handle:
            raise OSError("Could not create worker job")
        try:
            # Do not adopt an existing job or change another owner's policy.
            if error == _ERROR_ALREADY_EXISTS:
                raise OSError("Worker job already exists")
            if not self._api.SetInformationJobObject(
                self._handle,
                _EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(requested),
                ctypes.sizeof(requested),
            ):
                raise OSError("Could not configure worker job")
            actual = _ExtendedLimits()
            returned = _DWORD()
            if not self._api.QueryInformationJobObject(
                self._handle,
                _EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(actual),
                ctypes.sizeof(actual),
                ctypes.byref(returned),
            ):
                raise OSError("Could not verify worker job")
            wanted, applied = (
                requested.BasicLimitInformation,
                actual.BasicLimitInformation,
            )
            if (
                returned.value != ctypes.sizeof(actual)
                or applied.LimitFlags != wanted.LimitFlags
                or applied.ActiveProcessLimit != 1
                or applied.PerJobUserTimeLimit != wanted.PerJobUserTimeLimit
                or actual.ProcessMemoryLimit != requested.ProcessMemoryLimit
            ):
                raise OSError("Worker job limits were not applied")
        except BaseException:
            self.close()
            raise

    def verify_joined(self) -> None:
        # Lifetime count includes a departed interpreter behind a venv launcher.
        if not self._accounting(cast(int, self._handle)).TotalProcesses:
            raise OSError("Worker did not join its job")

    def cpu_exceeded(self, *, failed: bool = False) -> bool:
        if not self._cpu_limit:
            return False
        # A job is signaled for end-of-job time, not an arbitrary process exit.
        # ERROR_NOT_ENOUGH_QUOTA (1816) alone could be an unrelated native exit.
        state = self._api.WaitForSingleObject(self._handle, 0)
        if state not in (_WAIT_OBJECT_0, _WAIT_TIMEOUT):
            raise OSError("Could not read worker job state")
        if state == _WAIT_OBJECT_0:
            return True
        # The process handle can be signaled before the job. Compare user time
        # since the limit was set; both values use 100-ns ticks.
        return failed and self._accounting(cast(int, self._handle)).ThisPeriodTotalUserTime >= self._cpu_limit

    def _accounting(self, handle: int) -> _BasicAccounting:
        info = _BasicAccounting()
        returned = _DWORD()
        if not self._api.QueryInformationJobObject(
            handle,
            _BASIC_ACCOUNTING_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
            ctypes.byref(returned),
        ) or returned.value != ctypes.sizeof(info):
            raise OSError("Could not read worker job processes")
        return info

    def _drain(self, handle: int) -> None:
        # The reaped direct child can be a venv launcher; the interpreter in
        # this job may still be exiting with workspace files open.
        if not self._accounting(handle).ActiveProcesses:
            return
        # Like TerminateProcess, this starts termination and does not wait.
        if not self._api.TerminateJobObject(handle, 1):
            raise OSError("Could not terminate worker job")
        deadline = monotonic() + _DRAIN_SECONDS
        while self._accounting(handle).ActiveProcesses and monotonic() < deadline:
            sleep(_DRAIN_INTERVAL)

    def close(self, *, terminate: bool = False) -> None:
        """Close the job, first ending and draining its processes if asked.

        Failed setup never terminates: an existing name may be another owner's
        job. A drain that outlasts its bound is not an error; the handle is
        closed anyway and kill-on-close remains set.
        """
        if self._handle is not None:
            handle, self._handle = self._handle, None
            try:
                if terminate:
                    self._drain(handle)
            except BaseException as exc:
                if not self._api.CloseHandle(handle):
                    exc.add_note("Could not close worker job")
                raise
            if not self._api.CloseHandle(handle):
                raise OSError("Could not close worker job")
