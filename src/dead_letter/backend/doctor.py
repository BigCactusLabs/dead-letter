"""Health check runner for dead-letter doctor command."""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import shlex
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from dead_letter.backend.cli import _discard_stdout, _print_json_error, _write_text_stdout

CheckStatus = Literal["ok", "err", "skip"]

CORE_IMPORTS = [
    "mailparser",
    "nh3",
    "html_to_markdown",
    "selectolax",
    "icalendar",
    "idna",
    "yaml",
    "mailparser_reply",
    "mcp",
    "anyio",
]

CLI_EXTRAS = ["watchfiles"]
UI_EXTRAS = ["fastapi", "uvicorn", "httpx"]


@dataclass(frozen=True, slots=True)
class CheckResult:
    name: str
    status: CheckStatus
    message: str
    fix: str | None = None


def check_python_version() -> CheckResult:
    version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if sys.version_info >= (3, 12):
        return CheckResult("python_version", "ok", f"Python {version} (>= 3.12 required)")
    return CheckResult(
        "python_version",
        "err",
        f"Python {version} — requires >= 3.12",
        fix="install Python 3.12 or later from https://python.org",
    )


def check_core_dependencies() -> CheckResult:
    missing = []
    for mod in CORE_IMPORTS:
        try:
            importlib.import_module(mod)
        except (ImportError, ModuleNotFoundError):
            missing.append(mod)
    if not missing:
        return CheckResult("core_dependencies", "ok", f"Core dependencies: all {len(CORE_IMPORTS)} importable")
    first = missing[0]
    return CheckResult(
        "core_dependencies",
        "err",
        f"Core dependency missing: {first}",
        fix="pip install dead-letter",
    )


def _check_extras(name: str, modules: list[str], install_hint: str) -> CheckResult:
    available = []
    missing = []
    for mod in modules:
        try:
            importlib.import_module(mod)
            available.append(mod)
        except (ImportError, ModuleNotFoundError):
            missing.append(mod)
    label = name.replace("_", " ").title()
    if available and not missing:
        return CheckResult(name, "ok", f"{label}: {', '.join(available)} available")
    if not available:
        return CheckResult(name, "skip", f"{label}: not installed")
    first = missing[0]
    return CheckResult(name, "err", f"{label}: {first} missing", fix=f"pip install {install_hint}")


def check_cli_extras() -> CheckResult:
    return _check_extras("cli_extras", CLI_EXTRAS, "dead-letter[cli]")


def check_ui_extras() -> CheckResult:
    # The core mcp dependency installs uvicorn, so only fastapi shows that [ui]
    # was requested; without it, other importable UI modules are not a broken install.
    try:
        importlib.import_module("fastapi")
    except ModuleNotFoundError as exc:
        if exc.name == "fastapi":
            return CheckResult("ui_extras", "skip", "Ui Extras: not installed")
        missing = exc.name or "fastapi"
        return CheckResult(
            "ui_extras",
            "err",
            f"Ui Extras: {missing} missing",
            fix="pip install dead-letter[ui]",
        )
    except ImportError:
        return CheckResult(
            "ui_extras",
            "err",
            "Ui Extras: fastapi failed to import",
            fix="pip install dead-letter[ui]",
        )
    return _check_extras("ui_extras", UI_EXTRAS, "dead-letter[ui]")


def check_typesafe_analysis() -> CheckResult:
    """Report presence only: no SDK import, endpoint probe or credential echo.

    Installed/configured does not establish SDK compatibility, valid credentials,
    provider availability or consent. Absence is normal for local-only installs.
    """
    try:
        installed = importlib.util.find_spec("typesafe_sdk") is not None
    except (ImportError, ValueError):
        installed = False
    configured = bool(os.environ.get("TYPESAFE_API_KEY", "").strip())
    return CheckResult(
        "typesafe_analysis", "ok" if installed and configured else "skip",
        f"TypeSafe: installed={str(installed).lower()}, "
        f"configured={str(configured).lower()}; not contacted",
    )


def check_inbox_path(path: Path | None) -> CheckResult:
    if path is None:
        return CheckResult("inbox_path", "skip", "Inbox path: not configured")
    quoted_path = shlex.quote(str(path))
    if not path.exists():
        return CheckResult("inbox_path", "err", f"Inbox path: {path} (does not exist)", fix=f"mkdir -p {quoted_path}")
    if not path.is_dir():
        return CheckResult("inbox_path", "err", f"Inbox path: {path} (not a directory)", fix="provide a directory path")
    if not os.access(path, os.R_OK | os.X_OK):
        return CheckResult(
            "inbox_path",
            "err",
            f"Inbox path: {path} (not readable or traversable)",
            fix=f"check permissions with `ls -la {quoted_path}`",
        )
    return CheckResult("inbox_path", "ok", f"Inbox path: {path} (readable)")


def check_cabinet_path(path: Path | None) -> CheckResult:
    if path is None:
        return CheckResult("cabinet_path", "skip", "Cabinet path: not configured")
    quoted_path = shlex.quote(str(path))
    if not path.exists():
        return CheckResult("cabinet_path", "err", f"Cabinet path: {path} (does not exist)", fix=f"mkdir -p {quoted_path}")
    if not path.is_dir():
        return CheckResult("cabinet_path", "err", f"Cabinet path: {path} (not a directory)", fix="provide a directory path")
    if not os.access(path, os.W_OK | os.X_OK):
        return CheckResult("cabinet_path", "err", f"Cabinet path: {path} (not writable)", fix=f"check permissions with `ls -la {quoted_path}`")
    fd: int | None = None
    probe_path: str | None = None
    try:
        fd, probe_path = tempfile.mkstemp(dir=str(path), prefix=".dead-letter-doctor-", suffix=".tmp")
    except OSError:
        return CheckResult(
            "cabinet_path",
            "err",
            f"Cabinet path: {path} (not writable)",
            fix=f"check permissions with `ls -la {quoted_path}`",
        )
    finally:
        if fd is not None:
            os.close(fd)
        if probe_path is not None:
            try:
                os.unlink(probe_path)
            except OSError:
                pass
    return CheckResult("cabinet_path", "ok", f"Cabinet path: {path} (writable)")


def _load_settings_paths() -> tuple[Path | None, Path | None]:
    try:
        from dead_letter.backend.settings import SettingsStore
        settings = SettingsStore().load()
        if settings is None:
            return None, None
        return settings.inbox_path, settings.cabinet_path
    except Exception:
        return None, None


def run_doctor(*, json_output: bool = False) -> int:
    from dead_letter import __version__

    inbox_path, cabinet_path = _load_settings_paths()

    checks = [
        check_python_version(),
        check_core_dependencies(),
        check_cli_extras(),
        check_ui_extras(),
        check_typesafe_analysis(),
        check_inbox_path(inbox_path),
        check_cabinet_path(cabinet_path),
    ]

    errors = sum(1 for c in checks if c.status == "err")
    if json_output:
        data = {
            "schema_version": 1,
            "version": __version__,
            "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
            "platform": sys.platform,
            "checks": [
                {"name": c.name, "status": c.status, "message": c.message}
                | ({"fix": c.fix} if c.fix else {})
                for c in checks
            ],
        }
        text = json.dumps(data, indent=2, ensure_ascii=True, allow_nan=False, sort_keys=True)
    else:
        lines = ["", "dead-letter doctor", ""]
        for c in checks:
            tag = {"ok": "[ok]  ", "err": "[err] ", "skip": "[skip]"}[c.status]
            lines.append(f"  {tag} {c.message}")
            if c.fix:
                lines.append(f"         -> Fix: {c.fix}")
        lines += ["", f"{errors} issue{'s' if errors != 1 else ''} found." if errors else "All checks passed."]
        text = "\n".join(lines)

    try:
        _write_text_stdout(text + "\n")
    except OSError as exc:
        _discard_stdout()
        if json_output:
            _print_json_error("doctor_failed", "Could not write the report to stdout.", stage="doctor")
        else:
            print(f"doctor: cannot write to stdout: {exc.strerror or exc}", file=sys.stderr)
        return 1
    return 1 if errors else 0
