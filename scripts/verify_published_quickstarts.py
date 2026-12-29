"""Verify the clone-free published recipe quickstarts from clean empty folders.

Manual verification tool (never run online inside offline pytest/CI). Exercises
the exact commands readers run in:
- `docs/recipes/demo/README.md` (30-second EML conversion)
- `docs/recipes/takeout-to-obsidian.md` (5-message Takeout ZIP to vault bundles)

By default this downloads the synthetic sample files from the published git tag
(default `v0.4.11`), runs the released package outside this checkout via `uvx`
(or an explicit isolated `--python`), checks that input hashes match committed
samples and stay unchanged, validates `.dead-letter-report.json`, and compares
the five converted bundles byte for byte against
`docs/recipes/takeout-sample/vault/Email/Gmail/`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
REPO_SLUG = "BigCactusLabs/dead-letter"
DEFAULT_TAG = "v0.4.11"
DEFAULT_PACKAGE_SPEC = "dead-letter"
DEFAULT_PYTHON_VERSION = "3.12"

DEMO_EML_REL = "docs/recipes/fixtures/inbox/clients/order-update.eml"
DEMO_EML_NAME = "order-update.eml"
DEMO_EXPECTED_MD = "cedar-works-order-4821-revised-delivery.md"

TAKEOUT_ZIP_REL = "docs/recipes/takeout-sample/takeout-20260921T120000Z-001.zip"
TAKEOUT_ZIP_NAME = "takeout-20260921T120000Z-001.zip"
TAKEOUT_CAPTURE = ROOT / "docs/recipes/takeout-sample/capture.json"
TAKEOUT_EXPECTED_VAULT = ROOT / "docs/recipes/takeout-sample/vault/Email/Gmail"

_TAG_RE = re.compile(r"^[A-Za-z0-9._/-]+$")


class QuickstartFailure(RuntimeError):
    """Raised when a published quickstart contract check fails."""


class MissingToolError(RuntimeError):
    """Raised when a required external tool (such as uvx) is unavailable."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise QuickstartFailure(message)


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def expected_takeout_zip_sha256(capture_path: Path = TAKEOUT_CAPTURE) -> str:
    data = json.loads(capture_path.read_text(encoding="utf-8"))
    return str(data["input"]["zip_sha256"])


def validate_tag(tag: str) -> str:
    require(
        bool(_TAG_RE.match(tag)) and ".." not in tag and not tag.startswith("/"),
        f"invalid git tag/ref: {tag!r}",
    )
    return tag


def raw_github_url(tag: str, rel_path: str) -> str:
    safe_tag = validate_tag(tag)
    return f"https://raw.githubusercontent.com/{REPO_SLUG}/{safe_tag}/{rel_path}"


def download_file(url: str, dest: Path, *, timeout: int = 30) -> None:
    req = urllib.request.Request(
        url, headers={"User-Agent": "dead-letter-quickstart-verifier/1"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        require(resp.status == 200, f"HTTP {resp.status} downloading {url}")
        dest.write_bytes(resp.read())


def compare_bundle_trees(actual_dir: Path, expected_dir: Path) -> list[str]:
    """Compare bundle outputs byte for byte, ignoring report and resume metadata."""
    ignored_top = {".dead-letter-report.json", ".dead-letter-resume"}

    def collect_files(base: Path) -> dict[str, Path]:
        found: dict[str, Path] = {}
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(base)
            if rel.parts[0] in ignored_top:
                continue
            found[rel.as_posix()] = path
        return found

    expected_files = collect_files(expected_dir)
    actual_files = collect_files(actual_dir)
    diffs: list[str] = []

    for rel in sorted(expected_files.keys() | actual_files.keys()):
        if rel not in actual_files:
            diffs.append(f"missing: {rel}")
        elif rel not in expected_files:
            diffs.append(f"unexpected: {rel}")
        elif actual_files[rel].read_bytes() != expected_files[rel].read_bytes():
            diffs.append(f"content differs: {rel}")
    return diffs


def validate_mbox_report(report_path: Path, *, expected_version: str) -> dict[str, object]:
    require(report_path.is_file(), f"missing report: {report_path}")
    report = json.loads(report_path.read_text(encoding="utf-8"))
    require(report.get("schema_version") == 1, f"unexpected schema_version: {report!r}")
    gen_version = (report.get("generator") or {}).get("version")
    require(
        gen_version == expected_version,
        f"report generator.version {gen_version!r} != installed {expected_version!r}",
    )
    summary = report.get("summary")
    require(
        summary == {"total": 5, "written": 5, "skipped": 0, "errors": 0},
        f"unexpected report summary: {summary!r}",
    )
    return {
        "schema_version": report["schema_version"],
        "generator_version": gen_version,
        "summary": summary,
    }


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    if extra:
        env.update(extra)
    return env


def _run(
    cmd: list[str], *, cwd: Path, env: dict[str, str], timeout: int = 120
) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        cmd, cwd=cwd, env=env, text=True, capture_output=True, timeout=timeout
    )
    require(
        completed.returncode == 0,
        f"command failed ({completed.returncode}): {' '.join(cmd)}\n"
        f"stderr: {completed.stderr.strip()}\nstdout: {completed.stdout.strip()}",
    )
    return completed


def resolve_runner_commands(
    *,
    python_path: Path | None,
    package_spec: str,
    python_version: str,
) -> tuple[list[str], list[str]]:
    """Return (python_cmd, cli_cmd) for either --python or uvx."""
    if python_path is not None:
        bin_dir = python_path.absolute().parent
        suffix = ".exe" if sys.platform == "win32" else ""
        cli = bin_dir / f"dead-letter{suffix}"
        require(python_path.is_file(), f"interpreter not found: {python_path}")
        require(cli.is_file(), f"dead-letter CLI not found beside interpreter: {cli}")
        return ([str(python_path)], [str(cli)])

    if not shutil.which("uvx"):
        raise MissingToolError("uvx is not installed on PATH (or pass --python)")
    py_cmd = ["uvx", "--python", python_version, "--from", package_spec, "python"]
    cli_cmd = ["uvx", "--python", python_version, "--from", package_spec, "dead-letter"]
    return (py_cmd, cli_cmd)


def inspect_installed_package(
    python_cmd: list[str], *, allow_checkout: bool
) -> tuple[str, str]:
    completed = _run(
        [
            *python_cmd,
            "-c",
            "import dead_letter; print(dead_letter.__version__); print(dead_letter.__file__)",
        ],
        cwd=Path(tempfile.gettempdir()),
        env=_clean_env(),
    )
    lines = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
    require(len(lines) >= 2, f"unexpected package probe output: {completed.stdout!r}")
    version, module_file = lines[-2], lines[-1]
    if not allow_checkout:
        require(
            not Path(module_file).resolve().is_relative_to(ROOT.resolve()),
            f"import resolved inside checkout ({module_file}); pass --allow-checkout to permit",
        )
    return version, module_file


def fetch_or_copy(
    *, rel_path: str, dest: Path, tag: str, local_fixtures: bool
) -> str:
    if local_fixtures:
        src = ROOT / rel_path
        require(src.is_file(), f"local fixture missing: {src}")
        shutil.copy2(src, dest)
        return str(src)
    url = raw_github_url(tag, rel_path)
    download_file(url, dest)
    return url


def verify_demo_eml_quickstart(
    cli_cmd: list[str], *, work_dir: Path, tag: str, local_fixtures: bool
) -> dict[str, object]:
    trial = work_dir / "demo-trial"
    trial.mkdir()
    eml = trial / DEMO_EML_NAME
    source = fetch_or_copy(
        rel_path=DEMO_EML_REL, dest=eml, tag=tag, local_fixtures=local_fixtures
    )
    expected_eml_sha = sha256_file(ROOT / DEMO_EML_REL)
    sha_before = sha256_file(eml)
    require(
        sha_before == expected_eml_sha,
        f"downloaded EML sha256 {sha_before} != committed fixture {expected_eml_sha}",
    )

    _run([*cli_cmd, "convert", DEMO_EML_NAME, "--output", "out/"], cwd=trial, env=_clean_env())

    out_md = trial / "out" / DEMO_EXPECTED_MD
    require(out_md.is_file(), f"expected output missing: {out_md}")
    text = out_md.read_text(encoding="utf-8")
    require(text.startswith("---\n"), "converted Markdown missing YAML front matter")
    require(
        "subject: Cedar Works order 4821 - revised delivery" in text,
        "converted Markdown missing expected subject",
    )
    require(
        "Thursday, 17 September" in text,
        "converted Markdown missing expected body text",
    )
    sha_after = sha256_file(eml)
    require(sha_before == sha_after, "source order-update.eml changed during conversion")
    return {
        "source": source,
        "output": DEMO_EXPECTED_MD,
        "source_sha256": sha_before,
        "source_unchanged": True,
    }


def verify_takeout_zip_quickstart(
    cli_cmd: list[str],
    *,
    work_dir: Path,
    tag: str,
    local_fixtures: bool,
    installed_version: str,
    compare_vault: bool,
) -> dict[str, object]:
    trial = work_dir / "takeout-trial"
    trial.mkdir()
    zip_path = trial / TAKEOUT_ZIP_NAME
    source = fetch_or_copy(
        rel_path=TAKEOUT_ZIP_REL, dest=zip_path, tag=tag, local_fixtures=local_fixtures
    )
    expected_sha = expected_takeout_zip_sha256()
    sha_before = sha256_file(zip_path)
    require(
        sha_before == expected_sha,
        f"downloaded ZIP sha256 {sha_before} != capture.json {expected_sha}",
    )

    completed = _run(
        [
            *cli_cmd,
            "convert",
            TAKEOUT_ZIP_NAME,
            "--output",
            "vault/Email/Gmail",
            "--mbox-bundles",
            "--report",
        ],
        cwd=trial,
        env=_clean_env(),
    )
    combined = f"{completed.stdout}\n{completed.stderr}"
    require(
        "MBOX: 5 succeeded, 0 errors" in combined,
        f"expected MBOX summary not found in output: {combined!r}",
    )
    sha_after = sha256_file(zip_path)
    require(sha_before == sha_after, "Takeout ZIP changed during conversion")

    out_dir = trial / "vault/Email/Gmail"
    report_info = validate_mbox_report(
        out_dir / ".dead-letter-report.json", expected_version=installed_version
    )
    bundle_dirs = sorted(
        p.name for p in out_dir.iterdir() if p.is_dir() and not p.name.startswith(".")
    )
    require(len(bundle_dirs) == 5, f"expected 5 bundles, found {bundle_dirs}")

    vault_byte_match: bool | None = None
    if compare_vault:
        diffs = compare_bundle_trees(out_dir, TAKEOUT_EXPECTED_VAULT)
        require(not diffs, f"vault output differs from committed sample: {diffs}")
        vault_byte_match = True

    return {
        "source": source,
        "zip_sha256": sha_before,
        "zip_unchanged": True,
        "bundle_count": len(bundle_dirs),
        "report": report_info,
        "vault_byte_match": vault_byte_match,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--python",
        type=Path,
        default=None,
        help="Isolated interpreter path (uses the sibling dead-letter instead of uvx)",
    )
    parser.add_argument(
        "--package-spec",
        default=DEFAULT_PACKAGE_SPEC,
        help=(
            f"Package spec passed to uvx --from (default: {DEFAULT_PACKAGE_SPEC}, which "
            "intentionally exercises the latest published release; pin dead-letter==X.Y.Z "
            "when testing a specific version)"
        ),
    )
    parser.add_argument(
        "--python-version",
        default=DEFAULT_PYTHON_VERSION,
        help=f"Python version passed to uvx --python (default: {DEFAULT_PYTHON_VERSION})",
    )
    parser.add_argument(
        "--tag",
        default=DEFAULT_TAG,
        help=f"Git tag used for raw GitHub downloads (default: {DEFAULT_TAG})",
    )
    parser.add_argument(
        "--local-fixtures",
        action="store_true",
        help="Copy synthetic fixtures from this checkout instead of downloading from GitHub",
    )
    parser.add_argument(
        "--no-compare-vault",
        action="store_true",
        help="Skip byte-for-byte comparison against docs/recipes/takeout-sample/vault/",
    )
    parser.add_argument(
        "--allow-checkout",
        action="store_true",
        help="Allow dead_letter import to resolve inside this checkout (dev dry-runs only)",
    )
    args = parser.parse_args(argv)

    try:
        if not args.local_fixtures:
            validate_tag(args.tag)
        py_cmd, cli_cmd = resolve_runner_commands(
            python_path=args.python,
            package_spec=args.package_spec,
            python_version=args.python_version,
        )
        version, module_file = inspect_installed_package(
            py_cmd, allow_checkout=args.allow_checkout
        )
        with tempfile.TemporaryDirectory(prefix="dead-letter-quickstarts-") as temp:
            work_dir = Path(temp)
            demo_result = verify_demo_eml_quickstart(
                cli_cmd,
                work_dir=work_dir,
                tag=args.tag,
                local_fixtures=args.local_fixtures,
            )
            takeout_result = verify_takeout_zip_quickstart(
                cli_cmd,
                work_dir=work_dir,
                tag=args.tag,
                local_fixtures=args.local_fixtures,
                installed_version=version,
                compare_vault=not args.no_compare_vault,
            )
            payload: dict[str, object] = {
                "installed_version": version,
                "module_file": module_file,
                "fixture_mode": "local" if args.local_fixtures else f"tag:{args.tag}",
                "demo_eml": demo_result,
                "takeout_zip": takeout_result,
            }
        print(json.dumps(payload, indent=2))
        return 0
    except MissingToolError as error:
        print(f"UNABLE TO RUN: {error}", file=sys.stderr)
        return 2
    except (
        QuickstartFailure,
        OSError,
        subprocess.TimeoutExpired,
        KeyError,
        ValueError,
    ) as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
