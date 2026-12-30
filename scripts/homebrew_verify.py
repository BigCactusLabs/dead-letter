"""Verify a native macOS Homebrew installation against the acceptance checklist.

Stdlib-only module automating `docs/reference/publishing.md#manual-install-and-test`.
All subprocess invocations avoid `shell=True` and strip GitHub/Homebrew tokens.
"""
from __future__ import annotations

import argparse
from collections.abc import Mapping
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from homebrew_prepare import _brew_error_detail  # noqa: E402
from release_evidence import requires_mcp_extra  # noqa: E402
from smoke_mcpb import PUBLISHED_TOOLS, SmokeFailure, StdioClient  # noqa: E402

BREW_NAME = "BigCactusLabs/tap/dead-letter"
BREW_FORMULA = "dead-letter"
DEFAULT_FIXTURE = Path(__file__).resolve().parents[1] / "tests" / "core" / "fixtures" / "forwarded.eml"
STATUSES = ("passed", "failed", "skipped", "could-not-run")
STRIPPED_ENV_KEYS = ("GH_TOKEN", "GITHUB_TOKEN", "HOMEBREW_GITHUB_API_TOKEN")
SYNTHETIC_EML = (
    "From: Alice <alice@example.com>\r\n"
    "To: Bob <bob@example.com>\r\n"
    "Subject: Synthetic Homebrew Verification\r\n"
    "Date: Thu, 05 Mar 2026 10:10:00 +0000\r\n"
    "Message-ID: <homebrew-verify@example.com>\r\n"
    "MIME-Version: 1.0\r\n"
    "Content-Type: text/plain; charset=utf-8\r\n"
    "\r\n"
    "Synthetic verification body.\r\n"
)


def _public_env() -> dict[str, str]:
    env = dict(os.environ)
    for key in STRIPPED_ENV_KEYS:
        env.pop(key, None)
    env["HOMEBREW_NO_AUTO_UPDATE"] = "1"
    env["HOMEBREW_NO_ANALYTICS"] = "1"
    return env


def _make_check(
    name: str,
    status: str,
    detail: str,
    *,
    command: list[str] | None = None,
) -> dict:
    item: dict = {"name": name, "status": status, "detail": detail}
    if command is not None:
        item["command"] = command
    return item


def _run_subprocess(
    command: list[str],
    *,
    env: Mapping[str, str],
    timeout: int = 300,
) -> tuple[subprocess.CompletedProcess[str] | None, str | None]:
    try:
        completed = subprocess.run(
            command,
            env=dict(env),
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        return completed, None
    except subprocess.TimeoutExpired:
        return None, f"timed out after {timeout}s"
    except OSError as exc:
        return None, str(exc)


def _run_brew_check(
    name: str,
    command: list[str],
    *,
    env: Mapping[str, str],
    timeout: int = 300,
) -> dict:
    completed, error = _run_subprocess(command, env=env, timeout=timeout)
    if error is not None:
        return _make_check(name, "failed", error, command=command)
    assert completed is not None
    if completed.returncode != 0:
        detail = _brew_error_detail(completed.stderr, os.environ)
        msg = f"exit {completed.returncode}: {detail}" if detail else f"exit {completed.returncode}; inspect locally"
        return _make_check(name, "failed", msg, command=command)
    return _make_check(name, "passed", f"{shlex.join(command)} succeeded", command=command)


def _check_doctor_json(
    bin_dir: Path,
    *,
    expected_version: str | None,
    env: Mapping[str, str],
) -> tuple[dict, str | None]:
    executable = bin_dir / "dead-letter"
    command = [str(executable), "doctor", "--json"]
    if not executable.is_file():
        return _make_check("doctor-json", "failed", f"missing binary: {executable}", command=command), None
    completed, error = _run_subprocess(command, env=env, timeout=60)
    if error is not None:
        return _make_check("doctor-json", "failed", error, command=command), None
    assert completed is not None
    try:
        data = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        return _make_check("doctor-json", "failed", f"invalid JSON from doctor --json: {exc}", command=command), None
    if not isinstance(data, dict) or "version" not in data or "checks" not in data:
        return (
            _make_check("doctor-json", "failed", "doctor --json output missing 'version' or 'checks'", command=command),
            None,
        )
    observed = data["version"]
    observed_str = observed if isinstance(observed, str) else None
    if expected_version is not None and observed != expected_version:
        return (
            _make_check(
                "doctor-json",
                "failed",
                f"doctor reported version {observed!r}, expected {expected_version!r}",
                command=command,
            ),
            observed_str,
        )
    split_mcp = False
    if observed_str is not None:
        try:
            split_mcp = requires_mcp_extra(observed_str)
        except ValueError:
            split_mcp = False
    if split_mcp:
        if completed.returncode != 0:
            return (
                _make_check(
                    "doctor-json",
                    "failed",
                    f"doctor --json exited {completed.returncode} for {observed_str} (expected 0)",
                    command=command,
                ),
                observed_str,
            )
        by_name = (
            {item.get("name"): item.get("status") for item in data["checks"] if isinstance(item, dict)}
            if isinstance(data["checks"], list)
            else {}
        )
        for required_check in ("core_dependencies", "mcp_extras"):
            if by_name.get(required_check) != "ok":
                return (
                    _make_check(
                        "doctor-json",
                        "failed",
                        f"doctor --json check {required_check!r} was {by_name.get(required_check)!r}, expected 'ok'",
                        command=command,
                    ),
                    observed_str,
                )
    checks_count = len(data["checks"]) if isinstance(data["checks"], (list, dict)) else "?"
    return (
        _make_check(
            "doctor-json",
            "passed",
            f"version {observed!r} (doctor exit {completed.returncode}, {checks_count} checks)",
            command=command,
        ),
        observed_str,
    )


def _check_ui_absent(bin_dir: Path) -> dict:
    ui_path = bin_dir / "dead-letter-ui"
    if ui_path.exists() or ui_path.is_symlink():
        return _make_check("ui-absent", "failed", f"unexpected UI entrypoint present: {ui_path}")
    return _make_check("ui-absent", "passed", f"{ui_path} is absent")


def _check_mcp_stdio(bin_dir: Path, *, env: Mapping[str, str]) -> dict:
    executable = bin_dir / "dead-letter-mcp"
    command = [str(executable)]
    if not executable.is_file():
        return _make_check("mcp-stdio", "failed", f"missing binary: {executable}", command=command)
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=dict(env),
            text=True,
            encoding="utf-8",
        )
    except OSError as exc:
        return _make_check("mcp-stdio", "failed", str(exc), command=command)

    client: StdioClient | None = None
    try:
        client = StdioClient(process)
        client.request(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "dead-letter-homebrew-verify", "version": "1"},
            },
            timeout=30.0,
        )
        client.notify("notifications/initialized")
        tools_result = client.request("tools/list", timeout=30.0)
        raw_tools = tools_result.get("tools")
        if not isinstance(raw_tools, list):
            return _make_check("mcp-stdio", "failed", "tools/list response missing 'tools' list", command=command)
        tools = {
            tool["name"]
            for tool in raw_tools
            if isinstance(tool, dict) and isinstance(tool.get("name"), str)
        }
        if tools != PUBLISHED_TOOLS:
            missing = sorted(PUBLISHED_TOOLS - tools)
            extra = sorted(tools - PUBLISHED_TOOLS)
            return _make_check(
                "mcp-stdio",
                "failed",
                f"tools/list mismatch (missing={missing}, extra={extra})",
                command=command,
            )
        return _make_check(
            "mcp-stdio",
            "passed",
            f"verified {len(tools)} MCP tools: {', '.join(sorted(tools))}",
            command=command,
        )
    except (SmokeFailure, RuntimeError, OSError, ValueError, KeyError, TypeError) as exc:
        return _make_check("mcp-stdio", "failed", str(exc), command=command)
    finally:
        if process.stdin is not None and not process.stdin.closed:
            try:
                process.stdin.close()
            except OSError:
                pass
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        for stream in (process.stdout, process.stderr):
            if stream is not None and not stream.closed:
                try:
                    stream.close()
                except OSError:
                    pass
        if client is not None:
            client.close(timeout=1.0)


def _check_synthetic_convert(
    bin_dir: Path,
    *,
    fixture: Path | None,
    env: Mapping[str, str],
) -> dict:
    executable = bin_dir / "dead-letter"
    if not executable.is_file():
        return _make_check(
            "synthetic-convert",
            "failed",
            f"missing binary: {executable}",
            command=[str(executable), "convert"],
        )
    if fixture is not None and not fixture.is_file():
        return _make_check("synthetic-convert", "failed", f"fixture not found: {fixture}")

    with tempfile.TemporaryDirectory(prefix="dead-letter-brew-verify-") as tmp:
        tmp_dir = Path(tmp)
        if fixture is not None:
            src = tmp_dir / fixture.name
            shutil.copy2(fixture, src)
        elif DEFAULT_FIXTURE.is_file():
            src = tmp_dir / DEFAULT_FIXTURE.name
            shutil.copy2(DEFAULT_FIXTURE, src)
        else:
            src = tmp_dir / "synthetic.eml"
            src.write_text(SYNTHETIC_EML, encoding="utf-8", newline="")

        before_sha256 = hashlib.sha256(src.read_bytes()).hexdigest()
        out = tmp_dir / "out.md"
        command = [str(executable), "convert", str(src), "--output", str(out)]
        completed, error = _run_subprocess(command, env=env, timeout=60)
        if error is not None:
            return _make_check("synthetic-convert", "failed", error, command=command)
        assert completed is not None
        if completed.returncode != 0:
            detail = _brew_error_detail(completed.stderr, os.environ)
            msg = f"exit {completed.returncode}: {detail}" if detail else f"exit {completed.returncode}"
            return _make_check("synthetic-convert", "failed", msg, command=command)
        if not out.is_file():
            return _make_check("synthetic-convert", "failed", "conversion did not create output Markdown file", command=command)
        out_text = out.read_text(encoding="utf-8")
        if not out_text.lstrip().startswith("---"):
            return _make_check("synthetic-convert", "failed", "output Markdown missing YAML front matter ('---')", command=command)
        if not src.is_file():
            return _make_check("synthetic-convert", "failed", "source .eml was deleted (expected source preservation)", command=command)
        after_sha256 = hashlib.sha256(src.read_bytes()).hexdigest()
        if after_sha256 != before_sha256:
            return _make_check("synthetic-convert", "failed", "source .eml bytes changed after conversion", command=command)
        return _make_check(
            "synthetic-convert",
            "passed",
            f"converted {src.name} ({len(out_text)} chars) with YAML front matter and preserved source SHA-256",
            command=command,
        )


def _finalize(checks: list[dict], *, observed_version: str | None) -> dict:
    counts = {status: sum(item["status"] == status for item in checks) for status in STATUSES}
    exit_code = 1 if counts["failed"] else 2 if counts["could-not-run"] else 0
    return {
        "schema_version": 1,
        "formula": BREW_NAME,
        "version": observed_version,
        "checks": checks,
        "counts": counts,
        "exit_code": exit_code,
    }


def verify_homebrew(
    *,
    version: str | None = None,
    reinstall: bool = False,
    skip_install: bool = False,
    fixture: Path | None = None,
) -> dict:
    """Run the native Homebrew install and acceptance checklist."""
    if not shutil.which("brew"):
        return _finalize(
            [_make_check("brew-available", "could-not-run", "brew executable not found on PATH")],
            observed_version=None,
        )

    env = _public_env()
    checks: list[dict] = []

    fetch_cmd = ["brew", "fetch", "--build-from-source", BREW_NAME]
    if skip_install:
        checks.append(_make_check("brew-fetch", "skipped", "skipped (--skip-install)", command=fetch_cmd))
    else:
        checks.append(_run_brew_check("brew-fetch", fetch_cmd, env=env, timeout=600))

    checks.append(_run_brew_check("brew-style", ["brew", "style", BREW_NAME], env=env, timeout=120))
    checks.append(_run_brew_check("brew-audit", ["brew", "audit", "--strict", BREW_NAME], env=env, timeout=120))

    if skip_install:
        checks.append(
            _make_check(
                "brew-install",
                "skipped",
                "skipped (--skip-install)",
                command=["brew", "install", "--build-from-source", BREW_NAME],
            )
        )
    else:
        use_reinstall = reinstall
        if not use_reinstall:
            listed, list_err = _run_subprocess(["brew", "list", "--versions", BREW_NAME], env=env, timeout=60)
            if list_err is None and listed is not None and listed.returncode == 0 and listed.stdout.strip():
                use_reinstall = True
        subcommand = "reinstall" if use_reinstall else "install"
        checks.append(
            _run_brew_check(
                "brew-install",
                ["brew", subcommand, "--build-from-source", BREW_NAME],
                env=env,
                timeout=600,
            )
        )

    checks.append(_run_brew_check("brew-test", ["brew", "test", BREW_NAME], env=env, timeout=300))
    checks.append(_run_brew_check("brew-linkage", ["brew", "linkage", "--test", BREW_NAME], env=env, timeout=120))

    prefix_cmd = ["brew", "--prefix", BREW_FORMULA]
    prefix_proc, prefix_err = _run_subprocess(prefix_cmd, env=env, timeout=60)
    prefix_path: Path | None = None
    if prefix_err is not None:
        prefix_detail = prefix_err
    elif prefix_proc is None or prefix_proc.returncode != 0:
        stderr_detail = _brew_error_detail(prefix_proc.stderr, os.environ) if prefix_proc is not None else None
        code = prefix_proc.returncode if prefix_proc is not None else "?"
        prefix_detail = f"exit {code}: {stderr_detail}" if stderr_detail else f"exit {code}"
    elif not prefix_proc.stdout.strip():
        prefix_detail = "brew --prefix returned empty output"
    else:
        candidate = Path(prefix_proc.stdout.strip()) / "bin"
        if candidate.is_dir():
            prefix_path = candidate
            prefix_detail = ""
        else:
            prefix_detail = f"missing bin directory: {candidate}"

    observed_version: str | None = None
    if prefix_path is None:
        checks.append(_make_check("brew-prefix", "failed", prefix_detail, command=prefix_cmd))
        for skipped_name in ("doctor-json", "ui-absent", "mcp-stdio", "synthetic-convert"):
            checks.append(_make_check(skipped_name, "could-not-run", f"brew --prefix {BREW_FORMULA} failed"))
        return _finalize(checks, observed_version=observed_version)

    doctor_check, observed_version = _check_doctor_json(prefix_path, expected_version=version, env=env)
    checks.append(doctor_check)
    checks.append(_check_ui_absent(prefix_path))
    checks.append(_check_mcp_stdio(prefix_path, env=env))
    checks.append(_check_synthetic_convert(prefix_path, fixture=fixture, env=env))
    return _finalize(checks, observed_version=observed_version)


def format_report(report: dict, *, as_json: bool = False, as_markdown: bool = False) -> str:
    """Format verification output as text, JSON, or a PR acceptance checklist."""
    if as_json and as_markdown:
        raise ValueError("as_json and as_markdown are mutually exclusive")
    if as_json:
        return json.dumps(report, indent=2) + "\n"

    by_name = {item["name"]: item for item in report.get("checks", []) if isinstance(item, dict)}

    def box(all_names: tuple[str, ...]) -> str:
        return "[x]" if all(by_name.get(name, {}).get("status") == "passed" for name in all_names) else "[ ]"

    if as_markdown:
        version_suffix = f" {report['version']}" if report.get("version") else ""
        counts = report.get("counts", {})
        lines = [
            f"## Homebrew verification ({report.get('formula', BREW_NAME)}{version_suffix})",
            "",
            (
                f"Result: `exit_code={report.get('exit_code')}` "
                f"(passed={counts.get('passed', 0)}, failed={counts.get('failed', 0)}, "
                f"skipped={counts.get('skipped', 0)}, could-not-run={counts.get('could-not-run', 0)})."
            ),
            "",
            "- [ ] Review the formula diff and all regenerated resource versions/checksums.",
            f"- {box(('brew-audit',))} `brew audit --strict BigCactusLabs/tap/dead-letter`.",
            f"- {box(('brew-install',))} `brew install --build-from-source BigCactusLabs/tap/dead-letter` (or reinstall).",
            f"- {box(('brew-test', 'brew-linkage'))} `brew test BigCactusLabs/tap/dead-letter` and `brew linkage --test BigCactusLabs/tap/dead-letter`.",
            f"- {box(('synthetic-convert',))} Convert a synthetic `.eml` on native Apple silicon; check Markdown and source preservation.",
            f"- {box(('mcp-stdio',))} Verify `dead-letter-mcp` is installed and responds to MCP `initialize` and `tools/list`.",
            f"- {box(('ui-absent',))} Verify `dead-letter-ui` was not installed by this formula.",
            "- [ ] Rerun `release.py status` with original build evidence after a manual merge.",
        ]
        return "\n".join(lines) + "\n"

    version_label = f" ({report['version']})" if report.get("version") else ""
    lines = [
        f"Homebrew verification: {report.get('formula', BREW_NAME)}{version_label}",
        f"{'CHECK':<20} {'STATUS':<14} DETAIL",
    ]
    for item in report.get("checks", []):
        lines.append(f"{item['name']:<20} {item['status']:<14} {item['detail']}")
    counts = report.get("counts", {})
    lines.append(
        "Summary: "
        f"{counts.get('passed', 0)} passed, "
        f"{counts.get('failed', 0)} failed, "
        f"{counts.get('skipped', 0)} skipped, "
        f"{counts.get('could-not-run', 0)} could-not-run "
        f"(exit {report.get('exit_code')})"
    )
    return "\n".join(lines) + "\n"


def execute(args) -> int:
    """Entry point compatible with `scripts/release.py` subcommand dispatch."""
    as_json = bool(getattr(args, "json", False))
    as_markdown = bool(getattr(args, "markdown", False))
    if as_json and as_markdown:
        raise ValueError("--json and --markdown are mutually exclusive")
    report = verify_homebrew(
        version=getattr(args, "version", None),
        reinstall=bool(getattr(args, "reinstall", False)),
        skip_install=bool(getattr(args, "skip_install", False)),
        fixture=getattr(args, "fixture", None),
    )
    print(format_report(report, as_json=as_json, as_markdown=as_markdown), end="")
    return int(report["exit_code"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", help="expected dead-letter version reported by doctor --json")
    parser.add_argument("--reinstall", action="store_true", help="force brew reinstall --build-from-source")
    parser.add_argument("--skip-install", action="store_true", help="skip brew fetch and brew install/reinstall")
    parser.add_argument("--fixture", type=Path, help="optional .eml fixture path for synthetic conversion")
    output_mode = parser.add_mutually_exclusive_group()
    output_mode.add_argument("--json", action="store_true", help="emit JSON report")
    output_mode.add_argument("--markdown", action="store_true", help="emit GitHub PR checklist Markdown")
    return execute(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
