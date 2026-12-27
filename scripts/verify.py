"""One verification entry point; JSON on stdout, check output on stderr.

Run `uv sync --extra dev --locked` before source checks. No publishing commands
are used. Existing --dist-dir/--checksums artifacts are tested without rebuilding.
Exit 0: all passed; 1: a check failed; 2: checks could not run (no failures).
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib

ROOT = Path(__file__).resolve().parents[1]
PROFILES = ("core", "cli", "mcp", "ui", "benchmark", "sdist", "typesafe", "sdist-typesafe")
SUITES = ("core", "backend", "plugin", "frontend", "types", "metadata")
_STDERR_LOCK = threading.Lock()
_THREAD_STATE = threading.local()


def run_check(name: str, command: list[str], *, cwd: Path = ROOT, timeout: int = 1200) -> dict:
    result = {"name": name, "command": command}
    if not shutil.which(command[0]):
        return {**result, "status": "could-not-run", "reason": f"missing executable: {command[0]}"}
    captured: bytes | None = None
    buffered = bool(getattr(_THREAD_STATE, "buffer_output", False))
    defer = bool(getattr(_THREAD_STATE, "defer_output", False))
    if not buffered and not defer:
        print(f"\n== {name} ==", file=sys.stderr, flush=True)
    started = time.monotonic()
    try:
        if buffered or defer:
            completed = subprocess.run(
                command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                timeout=timeout, check=False,
            )
            captured = completed.stdout
        else:
            completed = subprocess.run(
                command, cwd=cwd, stdout=sys.stderr, stderr=sys.stderr,
                timeout=timeout, check=False,
            )
    except OSError as exc:
        result.update(status="could-not-run", reason=str(exc))
    except subprocess.TimeoutExpired as exc:
        if (buffered or defer) and exc.output:
            captured = exc.output if isinstance(exc.output, bytes) else exc.output.encode("utf-8", "replace")
        result.update(status="failed", reason=f"exceeded {timeout}s timeout")
    else:
        result.update(status="passed" if completed.returncode == 0 else "failed", returncode=completed.returncode)
    result["seconds"] = round(time.monotonic() - started, 3)
    if defer:
        _THREAD_STATE.deferred_output = (name, captured)
    elif buffered:
        with _STDERR_LOCK:
            print(f"\n== {name} ==", file=sys.stderr, flush=True)
            if captured:
                sys.stderr.buffer.write(captured)
                sys.stderr.buffer.flush()
    return result


def _authored_frontend_js() -> list[str]:
    static = ROOT / "src/dead_letter/frontend/static"
    return [
        p.relative_to(ROOT).as_posix()
        for p in sorted(static.rglob("*.js"))
        if "vendor" not in p.relative_to(static).parts
    ]


def source_commands(mode: str, suites: list[str] | None = None) -> list[tuple[str, list[str]]]:
    pytest = ["uv", "run", "--locked", "--no-sync", "pytest", "-n", "auto", "--dist=worksteal", "-q"]
    pyright = ["uv", "run", "--locked", "--no-sync", "pyright", "--pythonplatform"]
    frontend_js_check = (
        "const { execFileSync } = require('node:child_process');"
        " const files = process.argv.slice(1);"
        " if (files.length === 0) { console.error('no frontend JS files found'); process.exit(1); }"
        " let ok = true;"
        " for (const file of files) {"
        "   try { execFileSync(process.execPath, ['--check', file], { stdio: 'inherit' }); }"
        "   catch { ok = false; }"
        " }"
        " process.exit(ok ? 0 : 1);"
    )
    groups = {
        "core": [("core", pytest + ["tests/core"])],
        "backend": [("backend", pytest + ["tests/backend"])],
        "plugin": [
            ("plugin-tests", pytest + ["tests/plugin"]),
            ("plugin-schema", ["npx", "--yes", "@anthropic-ai/claude-code@2.1.295", "plugin", "validate", "plugin/"]),
            ("agent-skills", ["gh", "skill", "publish", "--dry-run"]),
        ],
        "frontend": [
            ("frontend-tests", ["node", "--test", *[str(p.relative_to(ROOT)) for p in sorted((ROOT / "tests/frontend").glob("*.test.js"))]]),
            ("frontend-syntax", ["node", "-e", frontend_js_check, *_authored_frontend_js()]),
        ],
        # Pyright assumes the host platform; name each one so every host reports the same errors.
        "types": [
            ("pyright-linux", [*pyright, "Linux"]),
            ("pyright-macos", [*pyright, "Darwin"]),
            ("pyright-windows", [*pyright, "Windows"]),
        ],
        "metadata": [("release-metadata", [sys.executable, "scripts/release.py", "check"])],
    }
    if suites is not None:
        return [item for suite in dict.fromkeys(suites) for item in groups[suite]]
    if mode == "quick":
        return groups["core"] + groups["backend"] + [groups["frontend"][1]]
    return [item for suite in SUITES for item in groups[suite]]


def _run_source_item(name: str, command: list[str], *, defer: bool = False) -> tuple[dict, tuple[str, bytes | None] | None]:
    if name == "frontend-tests" and len(command) == 2:
        # `node --test` with no paths can succeed without testing this suite.
        return {"name": name, "status": "failed", "reason": "no frontend test files found"}, None
    if name == "agent-skills" and shutil.which("gh"):
        try:
            probe = subprocess.run(["gh", "skill", "publish", "--help"], cwd=ROOT, capture_output=True, timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"name": name, "status": "could-not-run", "reason": f"gh skill availability probe failed: {type(exc).__name__}"}, None
        if probe.returncode:
            return {"name": name, "status": "could-not-run", "reason": "gh with skill support (2.90+) is required"}, None
    if not defer:
        return run_check(name, command), None
    _THREAD_STATE.defer_output = True
    _THREAD_STATE.deferred_output = None
    try:
        return run_check(name, command), _THREAD_STATE.deferred_output
    finally:
        _THREAD_STATE.defer_output = False
        _THREAD_STATE.deferred_output = None


def source_checks(mode: str, suites: list[str] | None) -> list[dict]:
    commands = source_commands(mode, suites)
    pytest_names = {"core", "backend", "plugin-tests"}
    pytest_items = [item for item in commands if item[0] in pytest_names]
    other_items = [item for item in commands if item[0] not in pytest_names]
    if not pytest_items or not other_items:
        return [_run_source_item(name, command)[0] for name, command in commands]

    by_name: dict[str, dict] = {}
    deferred: dict[str, tuple[str, bytes | None]] = {}
    # Overlap lightweight non-pytest checks with pytest while keeping live pytest
    # output uninterrupted and preserving canonical check ordering in output.
    with ThreadPoolExecutor(max_workers=min(4, len(other_items))) as executor:
        futures = {
            name: executor.submit(_run_source_item, name, command, defer=True)
            for name, command in other_items
        }
        for name, command in pytest_items:
            by_name[name], _ = _run_source_item(name, command)
        for name, future in futures.items():
            by_name[name], output = future.result()
            if output is not None:
                deferred[name] = output
    for name, _ in other_items:
        if name in deferred:
            label, captured = deferred[name]
            print(f"\n== {label} ==", file=sys.stderr, flush=True)
            if captured:
                sys.stderr.buffer.write(captured)
                sys.stderr.buffer.flush()
    return [by_name[name] for name, _ in commands]


def packaging_checks(directory: Path, manifest: Path, *, build: bool, version: str) -> list[dict]:
    results = []
    if build:
        results.append(run_check("build", ["uv", "build", "--out-dir", str(directory)]))
    if not results or results[-1]["status"] == "passed":
        results.append(run_check("package-metadata", [sys.executable, str(ROOT / "scripts/package_artifacts.py"),
                                                     "record" if build else "verify", "--dist-dir", str(directory),
                                                     "--checksums", str(manifest), "--version", version]))
    if results[-1]["status"] != "passed":
        # An invalid/unbuilt artifact is not safe to install; independent source
        # suites still run to completion in their own mode/CI jobs.
        return results + [{"name": name, "status": "could-not-run", "reason": "build/metadata prerequisite did not pass"}
                          for name in ("readme-render", *[f"installed-{p}" for p in PROFILES])]
    files = sorted(str(p) for p in directory.iterdir() if p.suffix == ".whl" or p.name.endswith(".tar.gz"))
    results.append(run_check("readme-render", ["uv", "tool", "run", "--from", "twine==7.0.0", "twine", "check", "--strict", *files]))
    if not shutil.which("uv"):
        return results + [{"name": f"installed-{profile}", "status": "could-not-run", "reason": "missing executable: uv"}
                          for profile in PROFILES]

    def run_profile(profile: str) -> dict:
        _THREAD_STATE.buffer_output = True
        try:
            return run_check(
                f"installed-{profile}",
                [sys.executable, str(ROOT / "scripts/smoke_package.py"),
                 "--dist-dir", str(directory), "--checksums", str(manifest),
                 "--version", version, "--profile", profile],
            )
        finally:
            _THREAD_STATE.buffer_output = False

    # Start the heaviest profiles first so they overlap with lighter ones, while
    # preserving canonical PROFILES order in the JSON output.
    schedule = sorted(PROFILES, key=lambda p: (0 if "typesafe" in p else 1, PROFILES.index(p)))
    workers = min(4, len(PROFILES), os.cpu_count() or 1)
    with ThreadPoolExecutor(max_workers=workers) as executor:
        by_profile = dict(zip(schedule, executor.map(run_profile, schedule), strict=True))
    results.extend(by_profile[profile] for profile in PROFILES)
    return results


def workflow_checks() -> list[dict]:
    actionlint_cmd = ["actionlint", "-color"]
    results: list[dict] = []
    if not shutil.which("actionlint"):
        results.append({
            "name": "actionlint",
            "command": actionlint_cmd,
            "status": "could-not-run",
            "reason": "missing executable: actionlint",
        })
    elif not shutil.which("shellcheck"):
        results.append({
            "name": "actionlint",
            "command": actionlint_cmd,
            "status": "could-not-run",
            "reason": "missing executable: shellcheck (required for actionlint shell checks)",
        })
    else:
        results.append(run_check("actionlint", actionlint_cmd))
    results.append(
        run_check("zizmor", ["uv", "tool", "run", "--from", "zizmor==1.30.1", "zizmor", "--no-progress", "--persona=regular", ".github/workflows"])
    )
    results.append(
        run_check("workflow-security", ["uv", "run", "--locked", "--no-sync", "pytest", "-q", "tests/plugin/test_workflow_security.py"])
    )
    return results


def summarize(mode: str, results: list[dict]) -> int:
    counts = {status: sum(item["status"] == status for item in results) for status in ("passed", "failed", "could-not-run")}
    code = 1 if counts["failed"] else 2 if counts["could-not-run"] else 0
    print(json.dumps({"schema_version": 1, "mode": mode, "results": results, "counts": counts, "exit_code": code}, indent=2))
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("quick", "full", "packaging", "workflows"))
    parser.add_argument("--suite", action="append", choices=SUITES, help="select an independent source suite (repeatable)")
    parser.add_argument("--dist-dir", type=Path, help="test these existing distributions; never rebuild them")
    parser.add_argument("--checksums", type=Path, help="required recorded build checksums with --dist-dir")
    args = parser.parse_args(argv)
    if bool(args.dist_dir) != bool(args.checksums):
        parser.error("--dist-dir and --checksums must be supplied together")
    if args.mode in ("packaging", "workflows") and args.suite:
        parser.error("--suite applies only to source checks")
    if args.mode != "packaging" and args.dist_dir:
        parser.error("--dist-dir applies only to packaging")
    if args.mode == "workflows":
        return summarize(args.mode, workflow_checks())
    if args.mode != "packaging":
        return summarize(args.mode, source_checks(args.mode, args.suite))
    try:
        version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
        if args.dist_dir:
            results = packaging_checks(args.dist_dir.resolve(), args.checksums.resolve(), build=False, version=version)
        else:
            with tempfile.TemporaryDirectory(prefix="dead-letter-package-") as temporary:
                root = Path(temporary)
                results = packaging_checks(root / "dist", root / "SHA256SUMS", build=True, version=version)
    except (OSError, ValueError, KeyError) as exc:
        results = [{"name": "packaging-setup", "status": "could-not-run", "reason": str(exc)}]
    return summarize(args.mode, results)


if __name__ == "__main__":
    raise SystemExit(main())
