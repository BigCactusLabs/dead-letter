"""Verify the clone-free published recipe quickstarts from clean empty folders.

Manual verification tool (never run online inside offline pytest/CI). Exercises
the exact commands readers run in:
- `docs/recipes/demo/README.md` (30-second EML conversion)
- `docs/recipes/takeout-to-obsidian.md` (5-message Takeout ZIP to vault bundles)
- `docs/recipes/takeout-web-ui.md` (optional `--check-webui` loopback check)

By default this downloads the synthetic sample files from the published git tag
(default `v0.4.11`), runs the released package outside this checkout via `uvx`
(or an explicit isolated `--python`), checks that input hashes match committed
samples and stay unchanged, validates `.dead-letter-report.json`, and compares
the five converted bundles byte for byte against
`docs/recipes/takeout-sample/vault/Email/Gmail/`.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
REPO_SLUG = "BigCactusLabs/dead-letter"
DEFAULT_TAG = "v0.4.11"
DEFAULT_PACKAGE_SPEC = "dead-letter"
DEFAULT_PYTHON_VERSION = "3.12"
WEBUI_STARTUP_TIMEOUT_SECONDS = 120.0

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


def compare_bundle_trees(
    actual_dir: Path,
    expected_dir: Path,
    *,
    normalize_markdown: Callable[[str], str] | None = None,
) -> list[str]:
    """Compare bundle outputs byte for byte, ignoring report and web-resume metadata."""
    ignored_top = {
        ".dead-letter-report.json",
        ".dead-letter-resume",
        ".dead-letter-web-job.json",
        ".dead-letter-web-job.lock",
    }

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
        elif normalize_markdown is not None and rel.endswith("/message.md"):
            actual_text = normalize_markdown(actual_files[rel].read_text(encoding="utf-8"))
            expected_text = expected_files[rel].read_text(encoding="utf-8")
            if actual_text != expected_text:
                diffs.append(f"content differs: {rel}")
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


def build_ui_package_spec(package_spec: str) -> str:
    """Attach `[ui]` extra to a PEP 508 package spec if not already present."""
    if "[ui]" in package_spec:
        return package_spec
    for sep in ("==", ">=", "<=", "~=", "!=", ">", "<", "@"):
        idx = package_spec.find(sep)
        if idx != -1:
            name, rest = package_spec[:idx].strip(), package_spec[idx:]
            if "[" in name:
                return name.replace("]", ",ui]", 1) + rest
            return f"{name}[ui]{rest}"
    if "[" in package_spec:
        return package_spec.replace("]", ",ui]", 1)
    return f"{package_spec}[ui]"


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    if extra:
        env.update(extra)
    return env


def build_isolated_home_env(
    temp_home: Path,
    *,
    base_env: dict[str, str] | None = None,
    platform: str | None = None,
) -> dict[str, str]:
    """Redirect HOME/USERPROFILE to `temp_home` while preserving host uv caches/tools."""
    env = dict(os.environ if base_env is None else base_env)
    env.pop("PYTHONPATH", None)
    plat = sys.platform if platform is None else platform
    real_home = Path.home()

    if plat == "win32":
        local_appdata = Path(
            env.get("LOCALAPPDATA") or (real_home / "AppData/Local")
        )
        env.setdefault("UV_CACHE_DIR", str(local_appdata / "uv/cache"))
        env.setdefault("UV_PYTHON_INSTALL_DIR", str(local_appdata / "uv/python"))
        env.setdefault("UV_TOOL_DIR", str(local_appdata / "uv/tools"))
        appdata = temp_home / "AppData/Roaming"
        appdata.mkdir(parents=True, exist_ok=True)
        env["USERPROFILE"] = str(temp_home)
        env["APPDATA"] = str(appdata)
        drive, rest = os.path.splitdrive(str(temp_home))
        if drive:
            env["HOMEDRIVE"] = drive
            env["HOMEPATH"] = rest or "\\"
        env["HOME"] = str(temp_home)
    else:
        xdg_cache = Path(env.get("XDG_CACHE_HOME") or (real_home / ".cache"))
        xdg_data = Path(env.get("XDG_DATA_HOME") or (real_home / ".local/share"))
        env.setdefault("UV_CACHE_DIR", str(xdg_cache / "uv"))
        env.setdefault("UV_PYTHON_INSTALL_DIR", str(xdg_data / "uv/python"))
        env.setdefault("UV_TOOL_DIR", str(xdg_data / "uv/tools"))
        env["HOME"] = str(temp_home)
        if plat != "darwin":
            env["XDG_CONFIG_HOME"] = str(temp_home / ".config")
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
    check_webui: bool,
) -> tuple[list[str], list[str], list[str] | None]:
    """Return (python_cmd, cli_cmd, ui_cmd) for either --python or uvx."""
    if python_path is not None:
        bin_dir = python_path.absolute().parent
        suffix = ".exe" if sys.platform == "win32" else ""
        cli = bin_dir / f"dead-letter{suffix}"
        require(python_path.is_file(), f"interpreter not found: {python_path}")
        require(cli.is_file(), f"dead-letter CLI not found beside interpreter: {cli}")
        ui_cmd: list[str] | None = None
        if check_webui:
            ui_bin = bin_dir / f"dead-letter-ui{suffix}"
            require(ui_bin.is_file(), f"dead-letter-ui not found: {ui_bin}")
            ui_cmd = [str(ui_bin)]
        return ([str(python_path)], [str(cli)], ui_cmd)

    if not shutil.which("uvx"):
        raise MissingToolError("uvx is not installed on PATH (or pass --python)")
    py_cmd = ["uvx", "--python", python_version, "--from", package_spec, "python"]
    cli_cmd = ["uvx", "--python", python_version, "--from", package_spec, "dead-letter"]
    ui_cmd = (
        [
            "uvx",
            "--python",
            python_version,
            "--from",
            build_ui_package_spec(package_spec),
            "dead-letter-ui",
        ]
        if check_webui
        else None
    )
    return (py_cmd, cli_cmd, ui_cmd)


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


def _tail_log(log_path: Path, max_chars: int = 2000) -> str:
    if not log_path.is_file():
        return ""
    text = log_path.read_text(encoding="utf-8", errors="replace")
    return text[-max_chars:].strip()


def _stop_process_tree(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    if sys.platform != "win32":
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except ProcessLookupError:
            return
    else:
        proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        if sys.platform != "win32":
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except ProcessLookupError:
                return
        else:
            proc.kill()
        proc.wait(timeout=5)


def verify_webui_takeout_quickstart(
    ui_cmd: list[str],
    *,
    work_dir: Path,
    zip_path: Path,
    expected_version: str,
    compare_vault: bool,
) -> dict[str, object]:
    home = work_dir / "webui-home"
    downloads = home / "Downloads"
    downloads.mkdir(parents=True)
    local_zip = downloads / TAKEOUT_ZIP_NAME
    shutil.copy2(zip_path, local_zip)
    zip_bytes = local_zip.read_bytes()
    zip_sha = sha256_file(local_zip)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    env = build_isolated_home_env(home)
    log_path = work_dir / "dead-letter-ui.log"
    with log_path.open("w", encoding="utf-8") as log_file:
        proc = subprocess.Popen(
            [*ui_cmd, "--host", "127.0.0.1", "--port", str(port)],
            cwd=work_dir,
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=(sys.platform != "win32"),
        )
    base = f"http://127.0.0.1:{port}"
    try:
        about: dict[str, object] | None = None
        deadline = time.monotonic() + WEBUI_STARTUP_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise QuickstartFailure(
                    f"dead-letter-ui exited early ({proc.returncode}): {_tail_log(log_path)}"
                )
            try:
                with urllib.request.urlopen(f"{base}/api/about", timeout=2) as resp:
                    about = json.loads(resp.read().decode("utf-8"))
                    break
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
                time.sleep(0.25)
        require(
            about is not None,
            f"dead-letter-ui did not respond within {WEBUI_STARTUP_TIMEOUT_SECONDS:.0f}s: "
            f"{_tail_log(log_path)}",
        )
        require(
            about.get("version") == expected_version,
            f"web UI /api/about version {about!r} != {expected_version!r}",
        )

        with urllib.request.urlopen(f"{base}/api/session", timeout=10) as resp:
            csrf = json.loads(resp.read().decode("utf-8"))["csrf_token"]

        def api_json(method: str, path: str, body: dict[str, object]) -> dict[str, object]:
            req = urllib.request.Request(
                f"{base}{path}",
                data=json.dumps(body).encode("utf-8"),
                method=method,
                headers={
                    "Content-Type": "application/json",
                    "x-dead-letter-csrf": csrf,
                },
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))

        def wait_job(job_id: str) -> dict[str, object]:
            job_deadline = time.monotonic() + 60.0
            while time.monotonic() < job_deadline:
                with urllib.request.urlopen(f"{base}/api/jobs/{job_id}", timeout=10) as resp:
                    job = json.loads(resp.read().decode("utf-8"))
                if job["status"] in ("succeeded", "completed_with_errors", "failed", "cancelled"):
                    return job
                time.sleep(0.2)
            raise QuickstartFailure(
                f"web UI job {job_id} did not finish in time: {_tail_log(log_path)}"
            )

        api_json(
            "PUT",
            "/api/settings",
            {"inbox_path": "~/letters/Inbox", "cabinet_path": "~/letters/Cabinet"},
        )

        # Flow A: browser upload (twice to verify -2 collision naming)
        def do_upload() -> dict[str, object]:
            url = f"{base}/api/mbox/uploads?options=" + urllib.parse.quote(
                json.dumps({"timeout_seconds": 30})
            )
            req = urllib.request.Request(
                url,
                data=zip_bytes,
                method="POST",
                headers={
                    "Content-Type": "application/octet-stream",
                    "x-dead-letter-csrf": csrf,
                    "X-Dead-Letter-Filename": urllib.parse.quote(TAKEOUT_ZIP_NAME),
                    "X-Dead-Letter-Upload-Length": str(len(zip_bytes)),
                },
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                created = json.loads(resp.read().decode("utf-8"))
            return wait_job(str(created["id"]))

        up1 = do_upload()
        up2 = do_upload()
        for label, job in (("upload-1", up1), ("upload-2", up2)):
            require(job["status"] == "succeeded", f"{label} status: {job['status']}")
            require(
                job["summary"] == {"written": 5, "skipped": 0, "errors": 0},
                f"{label} summary mismatch: {job['summary']}",
            )
        if compare_vault:
            diffs1 = compare_bundle_trees(
                Path(up1["output_location"]["job_path"]), TAKEOUT_EXPECTED_VAULT
            )
            require(not diffs1, f"upload-1 bundle diffs: {diffs1}")
            # upload-2 is stored as takeout-20260921T120000Z-001-2.zip, so its
            # message.md provenance records that suffixed archive basename; all
            # other files (source.eml, attachments) and normalized notes match.
            up2_dir = Path(up2["output_location"]["job_path"])
            up2_notes = sorted(up2_dir.glob("*/message.md"))
            require(len(up2_notes) == 5, f"upload-2 expected 5 notes, found {len(up2_notes)}")
            for note in up2_notes:
                require(
                    "archive: takeout-20260921T120000Z-001-2.zip"
                    in note.read_text(encoding="utf-8"),
                    f"upload-2 provenance missing -2 archive basename in {note.relative_to(up2_dir)}",
                )
            diffs2 = compare_bundle_trees(
                up2_dir,
                TAKEOUT_EXPECTED_VAULT,
                normalize_markdown=lambda s: s.replace(
                    "takeout-20260921T120000Z-001-2.zip", TAKEOUT_ZIP_NAME
                ),
            )
            require(not diffs2, f"upload-2 bundle diffs: {diffs2}")

        uploads_dir = home / "letters/Inbox/mbox-uploads"
        retained = sorted(p.name for p in uploads_dir.iterdir())
        require(
            retained == ["takeout-20260921T120000Z-001-2.zip", "takeout-20260921T120000Z-001.zip"],
            f"unexpected retained uploads: {retained}",
        )

        # Flow B: local-path import
        created_local = api_json(
            "POST",
            "/api/mbox/jobs",
            {"input_path": f"Downloads/{TAKEOUT_ZIP_NAME}", "options": {"timeout_seconds": 30}},
        )
        local_job = wait_job(str(created_local["id"]))
        require(local_job["status"] == "succeeded", f"local job status: {local_job['status']}")
        require(
            local_job["summary"] == {"written": 5, "skipped": 0, "errors": 0},
            f"local job summary mismatch: {local_job['summary']}",
        )
        require(sha256_file(local_zip) == zip_sha, "local-path Takeout ZIP changed")
        if compare_vault:
            diffs = compare_bundle_trees(
                Path(local_job["output_location"]["job_path"]), TAKEOUT_EXPECTED_VAULT
            )
            require(not diffs, f"local-path bundle diffs: {diffs}")

        return {
            "about_version": about["version"],
            "upload_retained_files": retained,
            "local_source_unchanged": True,
            "vault_byte_match": True if compare_vault else None,
        }
    finally:
        _stop_process_tree(proc)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--python",
        type=Path,
        default=None,
        help="Isolated interpreter path (uses sibling dead-letter/dead-letter-ui instead of uvx)",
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
        "--check-webui",
        action="store_true",
        help="Also run loopback dead-letter-ui upload + local-path Takeout checks",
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
        py_cmd, cli_cmd, ui_cmd = resolve_runner_commands(
            python_path=args.python,
            package_spec=args.package_spec,
            python_version=args.python_version,
            check_webui=args.check_webui,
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
            if args.check_webui and ui_cmd is not None:
                payload["takeout_webui"] = verify_webui_takeout_quickstart(
                    ui_cmd,
                    work_dir=work_dir,
                    zip_path=work_dir / "takeout-trial" / TAKEOUT_ZIP_NAME,
                    expected_version=version,
                    compare_vault=not args.no_compare_vault,
                )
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
