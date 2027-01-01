"""Test, build and smoke-test the native `dead-letter-pst` companion package.

Runs the locked Rust tests, builds the wheel with a pinned maturin, and installs
it with this checkout's `dead-letter` into a temporary venv outside the
repository. The repository's own `.venv` is never used or changed. Nothing is
published. Crates, maturin and Python dependencies may be downloaded.

JSON on stdout, check output on stderr.
Exit 0: all passed; 1: a check failed; 2: checks could not run (no failures).
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "packages" / "dead-letter-pst"
MANIFEST = PACKAGE / "Cargo.toml"
EMPTY_PST = PACKAGE / "tests" / "data" / "Empty.pst"
# An exact release within `build-system.requires` of the package.
MATURIN_VERSION = "1.17.3"
TEST_REQUIREMENTS = ("hypothesis", "pytest", "pytest-xdist", "pyyaml")
STATUSES = ("passed", "failed", "could-not-run", "skipped")

# Imports the native module directly, so it has a process of its own.
NATIVE_PROBE = '''\
"""Arguments: Empty.pst."""
from pathlib import Path
import sys
import tempfile

import dead_letter_pst

source = Path(sys.argv[1])
module = Path(dead_letter_pst.__file__).resolve()
if not module.is_relative_to(Path(sys.prefix).resolve()):
    raise SystemExit(f"dead_letter_pst was imported from outside the venv: {module}")
for name in ("inspect_pst", "extract_message"):
    if not callable(getattr(dead_letter_pst, name, None)):
        raise SystemExit(f"dead_letter_pst does not export {name}")

found = dead_letter_pst.inspect_pst(source, 1000, 1000)
state = (found["format"], found["items"], found["truncated"], found["unreadable_folders"])
if state != ("unicode", [], False, 0) or not found["folders"]:
    raise SystemExit(f"unexpected listing of Empty.pst: {found!r}")

with tempfile.TemporaryDirectory() as temporary:
    # wMagicClient "SO" instead of "SM" marks an offline cache ([MS-PST] 2.2.2.6).
    data = bytearray(source.read_bytes())
    data[8:10] = b"SO"
    cache = Path(temporary) / "cache.ost"
    cache.write_bytes(data)
    try:
        dead_letter_pst.inspect_pst(cache, 1000, 1000)
    except ValueError as exc:
        if exc.args != ("ost_unsupported",):
            raise SystemExit(f"unexpected .ost error: {exc.args!r}")
    else:
        raise SystemExit("an .ost header was accepted")
print("native probe passed")
'''

# Goes through the public API, which reads the archive only in worker processes.
CONVERT_PROBE = '''\
"""Arguments: Empty.pst."""
from pathlib import Path
import sys
import tempfile

import dead_letter
from dead_letter.core.pst import convert_pst, is_pst_backend_available

source = Path(sys.argv[1])
module = Path(dead_letter.__file__).resolve()
if not module.is_relative_to(Path(sys.prefix).resolve()):
    raise SystemExit(f"dead_letter was imported from outside the venv: {module}")
if not is_pst_backend_available():
    raise SystemExit("dead_letter does not find the installed dead_letter_pst")

with tempfile.TemporaryDirectory() as temporary:
    archive = Path(temporary).resolve() / "Empty.pst"
    archive.write_bytes(source.read_bytes())
    result = convert_pst(archive)
    counts = (result.converted, result.failed, result.skipped_non_mail.total, result.unreadable_folders)
    if not result.success or result.items or counts != (0, 0, 0, 0) or result.truncated:
        raise SystemExit(f"unexpected conversion result: {result!r}")
    if result.format != "unicode" or archive.read_bytes() != source.read_bytes():
        raise SystemExit("the archive was misread or changed")
if "dead_letter_pst" in sys.modules:
    raise SystemExit("the native module was loaded outside a worker process")
print("conversion probe passed")
'''


def isolated_environment() -> dict[str, str]:
    env = os.environ.copy()
    for key in (
        "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "UV_PROJECT", "UV_PROJECT_ENVIRONMENT",
        "UV_WORKING_DIRECTORY", "PYTEST_ADDOPTS", "PYTEST_PLUGINS",
    ):
        env.pop(key, None)
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    return env


def could_not_run(name: str, reason: str) -> dict:
    return {"name": name, "status": "could-not-run", "reason": reason}


def run_check(name: str, command: list[str], *, cwd: Path = ROOT, timeout: int = 900) -> dict:
    result = {"name": name, "command": command}
    print(f"\n== {name} ==", file=sys.stderr, flush=True)
    started = time.monotonic()
    try:
        completed = subprocess.run(
            command, cwd=cwd, env=isolated_environment(), stdout=sys.stderr, stderr=sys.stderr,
            timeout=timeout, check=False,
        )
    except OSError as exc:
        result.update(status="could-not-run", reason=str(exc))
    except subprocess.TimeoutExpired:
        result.update(status="failed", reason=f"exceeded {timeout}s timeout")
    else:
        result.update(status="passed" if completed.returncode == 0 else "failed", returncode=completed.returncode)
    result["seconds"] = round(time.monotonic() - started, 3)
    return result


def missing_tools(*tools: str) -> str | None:
    missing = [tool for tool in tools if not shutil.which(tool)]
    return f"missing executable: {', '.join(missing)}" if missing else None


def cargo_test_command() -> list[str]:
    return ["cargo", "test", "--manifest-path", str(MANIFEST), "--locked"]


def wheel_build_command(out: Path, python: str, maturin_version: str) -> list[str]:
    return [
        "uvx", "--from", f"maturin=={maturin_version}", "maturin", "build", "--release", "--locked",
        "--manifest-path", str(MANIFEST), "--out", str(out), "--interpreter", python,
    ]


def install_command(python: Path, constraints: Path, wheels: list[Path], *, tests: bool) -> list[str]:
    return [
        "uv", "--no-config", "pip", "install", "--python", str(python), "--constraints", str(constraints),
        *map(str, wheels), *(TEST_REQUIREMENTS if tests else ()),
    ]


def pytest_command(python: Path, paths: list[str]) -> list[str]:
    # Plugin autoload is off in the environment, so xdist is named.
    return [str(python), "-m", "pytest", "-p", "xdist.plugin", "-n", "auto", "--dist=worksteal",
            "-p", "no:cacheprovider", "-q", *paths]


def only_wheel(directory: Path, pattern: str) -> Path:
    found = sorted(directory.glob(pattern))
    if len(found) != 1:
        raise ValueError(f"expected one {pattern}, found {[path.name for path in found]}")
    return found[0]


def cargo_checks() -> list[dict]:
    reason = missing_tools("cargo")
    return [could_not_run("cargo-test", reason) if reason else run_check("cargo-test", cargo_test_command())]


def wheel_checks(root: Path, python: str, maturin_version: str, *, tests: bool) -> list[dict]:
    """Build and install in order; a failed step leaves the later ones unable to run."""
    names = ["wheel-build", "package-build", "wheel-smoke-constraints", "wheel-smoke-venv", "wheel-smoke-install",
             "wheel-smoke-native", "wheel-smoke-convert", *(["wheel-smoke-tests"] if tests else [])]
    results: list[dict] = []

    def stop(reason: str) -> list[dict]:
        return results + [could_not_run(name, reason) for name in names[len(results):]]

    reason = missing_tools("cargo", "uv", "uvx")
    interpreter = shutil.which(python)
    if reason or not interpreter:
        return stop(reason or f"missing Python interpreter: {python}")
    if root.is_relative_to(ROOT):
        return stop("set TMPDIR outside the checkout before testing packaged installs")
    # Commands run in other directories. Symlinks stay, since a venv depends on them.
    interpreter = os.path.abspath(interpreter)
    dist, package_dist, work, venv = root / "dist", root / "package-dist", root / "empty-cwd", root / "venv"
    constraints = root / "constraints.txt"
    venv_python = venv / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    work.mkdir()

    for name, command in (
        ("wheel-build", wheel_build_command(dist, interpreter, maturin_version)),
        # Through an sdist, as for a release, so that stale files in build/ stay out.
        ("package-build", ["uv", "build", "--out-dir", str(package_dist), str(ROOT)]),
        ("wheel-smoke-constraints", ["uv", "export", "--quiet", "--locked", "--extra", "dev", "--no-emit-project",
                                     "--no-hashes", "--output-file", str(constraints)]),
        ("wheel-smoke-venv", ["uv", "--no-config", "venv", "--python", interpreter, str(venv)]),
    ):
        results.append(run_check(name, command))
        if results[-1]["status"] != "passed":
            return stop(f"{name} did not pass")

    try:
        wheels = [only_wheel(dist, "dead_letter_pst-*.whl"), only_wheel(package_dist, "dead_letter-*.whl")]
    except ValueError as exc:
        results.append({"name": "wheel-smoke-install", "status": "failed", "reason": str(exc)})
        return stop("wheel-smoke-install did not pass")
    results.append(run_check(
        "wheel-smoke-install", install_command(venv_python, constraints, wheels, tests=tests), cwd=work,
    ))
    if results[-1]["status"] != "passed":
        return stop("wheel-smoke-install did not pass")

    # These do not depend on each other, so each one runs.
    for name, source in (("wheel-smoke-native", NATIVE_PROBE), ("wheel-smoke-convert", CONVERT_PROBE)):
        probe = root / f"{name}.py"
        try:
            probe.write_text(source, encoding="utf-8")
        except OSError as exc:
            results.append(could_not_run(name, str(exc)))
            continue
        results.append(run_check(name, [str(venv_python), "-I", str(probe), str(EMPTY_PST)], cwd=work, timeout=300))
    if tests:
        # Run from the checkout for `tests.*`; `src` is not on sys.path, so
        # `dead_letter` is still the installed wheel.
        paths = sorted(path.relative_to(ROOT).as_posix() for path in (ROOT / "tests" / "core").glob("test_pst*.py"))
        results.append(run_check("wheel-smoke-tests", pytest_command(venv_python, paths)))
    return results


def summarize(results: list[dict], maturin_version: str) -> int:
    counts = {status: sum(item["status"] == status for item in results) for status in STATUSES}
    code = 1 if counts["failed"] else 2 if counts["could-not-run"] else 0
    print(json.dumps({"schema_version": 1, "mode": "pst-package", "maturin_version": maturin_version,
                      "results": results, "counts": counts, "exit_code": code}, indent=2))
    return code


def maturin_version(value: str) -> str:
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value):
        raise argparse.ArgumentTypeError("must be an exact version such as " + MATURIN_VERSION)
    if not (1, 7) <= tuple(map(int, value.split(".")))[:2] < (2, 0):
        raise argparse.ArgumentTypeError("must satisfy >=1.7,<2.0, as packages/dead-letter-pst requires")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--skip-cargo", action="store_true", help="do not run the Rust tests")
    parser.add_argument("--skip-wheel", action="store_true", help="do not build, install and probe the wheel")
    parser.add_argument("--maturin-version", type=maturin_version, default=MATURIN_VERSION,
                        help="exact maturin release that builds the wheel (default: %(default)s)")
    parser.add_argument("--python", default=sys.executable,
                        help="interpreter for the build and the temporary venv, 3.12 or later (default: this one)")
    parser.add_argument("--run-pst-tests", action=argparse.BooleanOptionalAction, default=True,
                        help="also run tests/core/test_pst*.py against the installed wheels (default: yes)")
    args = parser.parse_args(argv)
    if args.skip_cargo and args.skip_wheel:
        parser.error("--skip-cargo and --skip-wheel leave nothing to run")

    results = [{"name": "cargo-test", "status": "skipped", "reason": "--skip-cargo"}] if args.skip_cargo else cargo_checks()
    if args.skip_wheel:
        results.append({"name": "wheel", "status": "skipped", "reason": "--skip-wheel"})
    else:
        try:
            with tempfile.TemporaryDirectory(prefix="dead-letter-pst-") as temporary:
                results += wheel_checks(Path(temporary).resolve(), args.python, args.maturin_version,
                                        tests=args.run_pst_tests)
        except OSError as exc:
            results.append(could_not_run("wheel-setup", str(exc)))
    return summarize(results, args.maturin_version)


if __name__ == "__main__":
    raise SystemExit(main())
