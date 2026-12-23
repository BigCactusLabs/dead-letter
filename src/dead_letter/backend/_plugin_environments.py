"""Remove the Claude plugin's Python environments from earlier plugin versions.

The plugin launcher gives each plugin version its own environment,
``<config dir>/plugins/data/<plugin id>/venv-N.N.N``, so every update leaves the
previous one behind. The server started from the newer environment removes them.
Any other layout makes this a no-op, and every doubt keeps the directory.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

_ENVIRONMENT_NAME = re.compile(r"venv-([0-9]+)\.([0-9]+)\.([0-9]+)")
_LEFTOVER_NAME = re.compile(r"venv-[0-9]+\.[0-9]+\.[0-9]+\.removing-[0-9]+")
_MIN_AGE_SECONDS = 24 * 60 * 60
_PS_TIMEOUT_SECONDS = 10
_SCRIPTS = "Scripts" if os.name == "nt" else "bin"
_CONSOLE_SCRIPT = "dead-letter-mcp.exe" if os.name == "nt" else "dead-letter-mcp"

# Given the data directory and candidate names, return the names in use.
InUseCheck = Callable[[Path, list[str]], set[str]]


def start_environment_cleanup() -> None:
    """Prune in a daemon thread; never raise, block, or write to stdout."""
    try:
        threading.Thread(target=_run, name="dead-letter-environment-cleanup", daemon=True).start()
    except Exception as exc:
        _report(f"old environment cleanup did not start: {type(exc).__name__}")


def _run() -> None:
    try:
        prune_stale_environments(sys.prefix, os.environ.get("UV_PROJECT_ENVIRONMENT"))
    except Exception as exc:
        _report(f"old environment cleanup failed: {type(exc).__name__}")


def prune_stale_environments(prefix: str, configured: str | None, *, in_use: InUseCheck | None = None) -> None:
    """Remove unused environments older than the one at ``prefix``.

    ``configured`` is the value of ``UV_PROJECT_ENVIRONMENT``.
    """
    running = Path(prefix)
    if not _is_plugin_environment(running, configured):
        return
    parent = running.parent
    running_version = _version(running.name)
    leftovers: list[Path] = []
    candidates: list[Path] = []
    for entry in sorted(parent.iterdir()):
        if _LEFTOVER_NAME.fullmatch(entry.name):
            if _is_real_directory(entry):
                leftovers.append(entry)
            continue
        version = _version(entry.name)
        if version is None or running_version is None or version >= running_version:
            continue
        if _is_real_directory(entry) and _has_environment_files(entry) and _is_old(entry):
            candidates.append(entry)

    busy: set[str] = set()
    if candidates:
        check = in_use or (_windows_in_use if os.name == "nt" else _posix_in_use)
        try:
            busy = check(parent, [entry.name for entry in candidates])
        except Exception as exc:
            _report(f"kept old environments, in-use check failed: {type(exc).__name__}")
            return

    for entry in leftovers:
        _delete(entry, entry.name, report_failure=False)
    for entry in candidates:
        if entry.name not in busy:
            _remove(entry)


def _is_plugin_environment(running: Path, configured: str | None) -> bool:
    """Whether ``running`` is the environment the plugin launcher selected."""
    if not configured or not running.is_absolute() or ".." in running.parts:
        return False
    parent = running.parent
    if _version(running.name) is None or parent.parent.name != "data" or parent.parent.parent.name != "plugins":
        return False
    # The in-use check looks for the data directory's name, so a link there
    # could hide a process that was started through the other name.
    if not _is_real_directory(running) or not _is_real_directory(parent):
        return False
    try:
        same = os.path.samefile(configured, running)
    except (OSError, ValueError):
        return False
    return same and _has_environment_files(running)


def _version(name: str) -> tuple[int, int, int] | None:
    match = _ENVIRONMENT_NAME.fullmatch(name)
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


def _is_real_directory(path: Path) -> bool:
    try:
        return stat.S_ISDIR(path.lstat().st_mode) and not path.is_junction()
    except OSError:
        return False


def _has_environment_files(environment: Path) -> bool:
    try:
        return all(
            stat.S_ISREG(path.lstat().st_mode)
            for path in (environment / "pyvenv.cfg", environment / _SCRIPTS / _CONSOLE_SCRIPT)
        )
    except OSError:
        return False


def _is_old(environment: Path) -> bool:
    """Whether ``pyvenv.cfg`` is old enough that uv cannot still be building."""
    try:
        return time.time() - (environment / "pyvenv.cfg").lstat().st_mtime >= _MIN_AGE_SECONDS
    except OSError:
        return False


def _posix_in_use(parent: Path, names: list[str]) -> set[str]:
    """Find candidates named in a process command line; raise when unsure."""
    # ps may rewrite other characters, which would hide a match.
    if not (parent.name.isascii() and parent.name.isprintable()) or "\\" in parent.name:
        raise ValueError("data directory name may not appear verbatim in ps output")
    # -ww lifts the width limit. Each -o takes one column because POSIX reads
    # everything after "=" as the header. stdin is the MCP channel: never share it.
    listing = subprocess.run(
        ["ps", "-A", "-ww", "-o", "pid=", "-o", "args="],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        timeout=_PS_TIMEOUT_SECONDS, check=True, encoding="utf-8", errors="replace",
    ).stdout
    # A listing without this process is not the full listing that was asked for.
    if not re.search(rf"^ *{os.getpid()} +\S", listing, re.MULTILINE):
        raise ValueError("unexpected ps output")
    return {name for name in names if f"{parent.name}/{name}/" in listing}


def _windows_in_use(parent: Path, names: list[str]) -> set[str]:
    """Find candidates whose executables are locked, as running ones are."""
    busy: set[str] = set()
    for name in names:
        for executable in ("python.exe", "dead-letter-mcp.exe"):
            try:
                # Opens for writing without truncating; nothing is written.
                with (parent / name / "Scripts" / executable).open("r+b"):
                    pass
            except OSError:
                busy.add(name)
    return busy


def _remove(environment: Path) -> None:
    # Rename first: a launcher must never find a half-deleted environment.
    leftover = environment.with_name(f"{environment.name}.removing-{os.getpid()}")
    try:
        environment.rename(leftover)
    except OSError as exc:
        # On Windows this means that a process still has a file open inside. A
        # missing directory was taken by another server doing the same cleanup.
        if os.name != "nt" and not isinstance(exc, FileNotFoundError):
            _report(f"could not remove old environment {environment.name}: {type(exc).__name__}")
        return
    _delete(leftover, environment.name, report_failure=True)


def _delete(directory: Path, label: str, *, report_failure: bool) -> None:
    errors: list[BaseException] = []
    # rmtree removes links themselves and does not enter them.
    shutil.rmtree(directory, onexc=lambda _function, _path, exc: errors.append(exc))
    if not os.path.lexists(directory):
        _report(f"removed old environment {label}")
    elif report_failure:
        reason = type(errors[0]).__name__ if errors else "unknown error"
        _report(f"could not fully remove old environment {label}: {reason}")


def _report(message: str) -> None:
    # Not sys.stderr: a daemon thread holding its lock at interpreter exit
    # aborts the process.
    if sys.stderr is not None:
        with suppress(OSError):
            os.write(2, f"dead-letter-mcp: {message}\n".encode("utf-8", "backslashreplace"))
