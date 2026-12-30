"""Build the dead-letter MCPB bundle from `mcpb/`.

Stages the committed bundle source into `build/mcpb/`, locks its dependencies so a
`uv.lock` ships with the bundle, then validates and packs it with the `mcpb` CLI.

Usage: uv run python scripts/build_mcpb.py [--output-dir dist] [--local-source PATH]
"""

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
MCPB_SOURCE = REPO_ROOT / "mcpb"
STAGE_DIR = REPO_ROOT / "build" / "mcpb"
# 512x512 is the size the mcpb validator recommends for bundle icons.
ICON_SOURCE = REPO_ROOT / "docs" / "brand" / "production" / "readme-logo.png"
MCPB_CLI = "@anthropic-ai/mcpb@2.1.2"


class VersionMismatch(Exception):
    """Raised when the bundle sources disagree with the package version."""


def read_package_version(pyproject_path: Path) -> str:
    """Return the `dead-letter` version declared in the root pyproject."""
    with pyproject_path.open("rb") as handle:
        return tomllib.load(handle)["project"]["version"]


def check_versions(package_version: str, manifest: dict, bundle_project: dict) -> None:
    """Assert the manifest, bundle project, and dependency pin match the package.

    Raises VersionMismatch with every problem found, so one run reports them all.
    """
    problems: list[str] = []

    manifest_version = manifest.get("version")
    if manifest_version != package_version:
        problems.append(
            f"mcpb/manifest.json version {manifest_version!r} != package version {package_version!r}"
        )

    project_version = bundle_project.get("project", {}).get("version")
    if project_version != package_version:
        problems.append(
            f"mcpb/pyproject.toml version {project_version!r} != package version {package_version!r}"
        )

    expected_pin = f"dead-letter[mcp]=={package_version}"
    dependencies = bundle_project.get("project", {}).get("dependencies", [])
    if expected_pin not in dependencies:
        problems.append(
            f"mcpb/pyproject.toml dependencies {dependencies!r} must pin {expected_pin!r}"
        )

    if problems:
        raise VersionMismatch("; ".join(problems))


def run(command: list[str], *, cwd: Path | None = None) -> None:
    """Run a command, echoing it first and failing the build on a non-zero exit.

    The executable is resolved with ``shutil.which`` so that ``npx`` finds its
    ``npx.cmd`` shim on Windows, where ``CreateProcess`` ignores ``PATHEXT``.
    """
    executable = shutil.which(command[0])
    if executable is None:
        raise SystemExit(f"error: {command[0]!r} is not on PATH")
    print(f"$ {' '.join(command)}", flush=True)
    subprocess.run([executable, *command[1:]], cwd=cwd, check=True)


def is_pypi_lag_error(output: str) -> bool:
    """Return True when `uv` output indicates the new release is not yet on PyPI."""
    lowered = output.lower()
    return "no version of dead-letter" in lowered or "no solution found" in lowered


def lock_staged_bundle(
    stage_dir: Path,
    *,
    local_source: Path | None,
    exclude_newer: str | None = None,
    attempts: int = 8,
    interval: float = 15.0,
) -> None:
    """Lock dependencies for the staged bundle, retrying transient PyPI lag."""
    if attempts < 1 or interval < 0:
        raise ValueError("attempts must be >= 1 and interval >= 0")
    executable = shutil.which("uv")
    if executable is None:
        raise SystemExit("error: 'uv' is not on PATH")

    command = ["uv", "lock", "--directory", str(stage_dir)]
    if local_source is None:
        command.extend(["--refresh-package", "dead-letter"])
    if exclude_newer:
        command.extend(["--exclude-newer", exclude_newer])
    max_attempts = 1 if local_source is not None else attempts
    for attempt in range(1, max_attempts + 1):
        print(f"$ {' '.join(command)}", flush=True)
        try:
            result = subprocess.run(
                [executable, *command[1:]],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            returncode = result.returncode
            stdout = result.stdout or ""
            stderr = result.stderr or ""
        except subprocess.CalledProcessError as error:
            returncode = error.returncode
            stdout = error.stdout or ""
            stderr = error.stderr or ""

        if stdout:
            print(stdout, end="", flush=True)
        if stderr:
            print(stderr, end="", file=sys.stderr, flush=True)
        if returncode == 0:
            return

        if (
            local_source is None
            and attempt < max_attempts
            and is_pypi_lag_error(f"{stdout}\n{stderr}")
        ):
            print(
                f"uv lock did not see dead-letter on PyPI yet "
                f"(attempt {attempt}/{max_attempts}); retrying in {interval:g}s...",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(interval)
            continue
        raise subprocess.CalledProcessError(returncode, command, output=stdout, stderr=stderr)


def stage_bundle(local_source: Path | None, *, exclude_newer: str | None = None) -> None:
    """Copy `mcpb/` into `build/mcpb/`, add the icon, and lock dependencies."""
    if STAGE_DIR.exists():
        shutil.rmtree(STAGE_DIR)
    STAGE_DIR.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(MCPB_SOURCE, STAGE_DIR)

    if not ICON_SOURCE.is_file():
        raise SystemExit(f"error: missing icon source {ICON_SOURCE}")
    shutil.copyfile(ICON_SOURCE, STAGE_DIR / "icon.png")

    staged_pyproject = STAGE_DIR / "pyproject.toml"
    if exclude_newer:
        if any(ch in exclude_newer for ch in ('"', "\\", "\r", "\n")) or any(
            ord(ch) < 32 for ch in exclude_newer
        ):
            raise ValueError(f"invalid --exclude-newer value: {exclude_newer!r}")
        pyproject_text = staged_pyproject.read_text(encoding="utf-8")
        if "[tool.uv]\n" not in pyproject_text:
            raise SystemExit("error: staged mcpb/pyproject.toml is missing [tool.uv]")
        staged_pyproject.write_text(
            pyproject_text.replace(
                "[tool.uv]\n",
                f'[tool.uv]\nexclude-newer = "{exclude_newer}"\n',
                1,
            ),
            encoding="utf-8",
        )

    if local_source is not None:
        print(
            "NOTE: --local-source overrides the published dependency with a local "
            f"checkout ({local_source}). The resulting bundle is NOT releasable.",
            flush=True,
        )
        staged_pyproject.write_text(
            staged_pyproject.read_text(encoding="utf-8")
            + "\n[tool.uv.sources]\n"
            + f'dead-letter = {{ path = "{local_source.as_posix()}", editable = true }}\n',
            encoding="utf-8",
        )

    lock_staged_bundle(STAGE_DIR, local_source=local_source, exclude_newer=exclude_newer)


def write_checksum(archive: Path) -> str:
    """Write `<archive>.sha256` in sha256sum format and return the hex digest."""
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_name(archive.name + ".sha256").write_text(
        f"{digest}  {archive.name}\n", encoding="utf-8"
    )
    return digest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=REPO_ROOT / "dist",
        help="directory for the packed .mcpb archive (default: dist/)",
    )
    parser.add_argument(
        "--local-source",
        type=Path,
        default=None,
        help="build against an unreleased dead-letter checkout instead of PyPI",
    )
    parser.add_argument(
        "--exclude-newer",
        default=None,
        help="RFC 3339 timestamp cutoff forwarded to `uv lock --exclude-newer`",
    )
    args = parser.parse_args()

    package_version = read_package_version(REPO_ROOT / "pyproject.toml")
    manifest = json.loads((MCPB_SOURCE / "manifest.json").read_text(encoding="utf-8"))
    with (MCPB_SOURCE / "pyproject.toml").open("rb") as handle:
        bundle_project = tomllib.load(handle)

    try:
        check_versions(package_version, manifest, bundle_project)
    except VersionMismatch as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    local_source = args.local_source.resolve() if args.local_source else None
    stage_bundle(local_source, exclude_newer=args.exclude_newer)

    output_dir = args.output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    archive = output_dir / f"dead-letter-mcp-{package_version}.mcpb"

    run(["npx", "--yes", MCPB_CLI, "validate", str(STAGE_DIR / "manifest.json")])
    run(["npx", "--yes", MCPB_CLI, "pack", str(STAGE_DIR), str(archive)])

    digest = write_checksum(archive)
    print(f"built {archive}")
    print(f"sha256 {digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
