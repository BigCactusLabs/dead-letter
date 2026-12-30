"""Release metadata checks, dry-run preparation, guarded cutting, and asset uploads.

Use Python 3.12+. `check`, `prepare`, `prepare-plugin`, and `release-notes` are
offline; preparation prints a patch for review and `git apply`. `wait-pypi` reads
the network; `upload-assets` writes immutable GitHub release assets. `cut` and
`cut-plugin` print a verified dry-run plan by default and only tag, push, or
create a GitHub release when `--publish` is explicitly passed. `status` is
GET-only. `homebrew-prepare` prints a plan unless --write or --open-pr is
explicitly selected; it never merges. See docs/reference/publishing.md.
"""
from __future__ import annotations

import argparse
import ast
from datetime import date, datetime, timedelta
import difflib
import hashlib
import json
import re
import shutil
import sys
import subprocess
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
FILES = (
    "pyproject.toml", "uv.lock", "src/dead_letter/__init__.py", "server.json",
    "mcpb/manifest.json", "mcpb/pyproject.toml", ".well-known/ard.json",
    "plugin/.claude-plugin/plugin.json", "plugin/.mcp.json",
    "plugin/pyproject.toml", "plugin/uv.lock", "plugin/.python-version",
)
SERVER = "io.github.BigCactusLabs/dead-letter"
ASSET_ROOT = "https://github.com/BigCactusLabs/dead-letter/releases/download"
PLUGIN_LAUNCHER = {
    "command": "uv",
    "args": ["run", "--frozen", "--isolated", "--project", "${CLAUDE_PLUGIN_ROOT}", "dead-letter-mcp"],
}
# Historical plugin launcher forms retained for release_status.py verification:
# - 0.4.14–0.4.15: --isolated with no env
# - 0.4.16–0.4.17: persistent UV_PROJECT_ENVIRONMENT under ${CLAUDE_PLUGIN_DATA}/venv-<version>
# - 0.4.18–0.5.0: persistent UV_PROJECT_ENVIRONMENT + DEAD_LETTER_MCP_DISABLE_SKILLS=1
# Claude Desktop's PluginMcpHostConfig rejects UV_PROJECT_ENVIRONMENT as a
# reserved variable name, so 0.5.1+ returns to --isolated with skills disabled.
ISOLATED_PLUGIN_ARGS = PLUGIN_LAUNCHER["args"]
DATA_VENV_PLUGIN_ARGS = ["run", "--frozen", "--project", "${CLAUDE_PLUGIN_ROOT}", "dead-letter-mcp"]
MCP_EXTRA_SPLIT_VERSION = (0, 6, 0)


def requires_mcp_extra(version: str) -> bool:
    """Whether ``version`` ships MCP in the optional ``[mcp]`` extra (>= 0.6.0)."""
    return tuple(map(int, stable(version).split("."))) >= MCP_EXTRA_SPLIT_VERSION


def plugin_requirement(pin: str) -> str:
    """Canonical plugin/pyproject.toml dependency for exact package ``pin``."""
    pin = stable(pin)
    return f"dead-letter[mcp]=={pin}" if requires_mcp_extra(pin) else f"dead-letter=={pin}"


def plugin_environment(plugin_version: str | None = None) -> dict[str, str]:
    """Environment for plugin 0.5.1+ (--isolated; avoids reserved UV_PROJECT_ENVIRONMENT).

    The plugin ships its own skill, so its server must not serve the portable one.
    """
    del plugin_version
    return {"DEAD_LETTER_MCP_DISABLE_SKILLS": "1"}


def data_venv_plugin_environment(plugin_version: str) -> dict[str, str]:
    """Plugin releases 0.4.18–0.5.0: per-version data venv plus MCP skills opt-out."""
    return {**legacy_plugin_environment(plugin_version), "DEAD_LETTER_MCP_DISABLE_SKILLS": "1"}


def legacy_plugin_environment(plugin_version: str) -> dict[str, str]:
    """Plugin releases 0.4.16 and 0.4.17, before the server could serve a skill."""
    return {"UV_PROJECT_ENVIRONMENT": f"${{CLAUDE_PLUGIN_DATA}}/venv-{plugin_version}"}


def stable(value: str) -> str:
    if not isinstance(value, str) or not VERSION.fullmatch(value):
        raise ValueError(f"expected stable X.Y.Z version, got {value!r}")
    return value


def newer(value: str, previous: str) -> None:
    if tuple(map(int, stable(value).split("."))) <= tuple(map(int, stable(previous).split("."))):
        raise ValueError(f"new version {value} must be greater than {previous}")


def read_sources(root: Path) -> dict[str, str]:
    return {name: (root / name).read_text(encoding="utf-8") for name in FILES}


def one(items: list, label: str):
    if len(items) != 1:
        raise ValueError(f"expected exactly one {label}, found {len(items)}")
    return items[0]


def launcher_pin(data: dict) -> str:
    """Read the exact runtime pin from the plugin's uv project."""
    pin = one(data["project"]["dependencies"], "plugin runtime dependency")
    if not isinstance(pin, str):
        raise ValueError("plugin/pyproject.toml must use an exact dead-letter pin")
    for prefix, expects_extra in (("dead-letter[mcp]==", True), ("dead-letter==", False)):
        if pin.startswith(prefix):
            version = stable(pin[len(prefix):])
            if requires_mcp_extra(version) != expects_extra:
                expected = plugin_requirement(version)
                raise ValueError(f"plugin/pyproject.toml must pin {expected} for dead-letter {version}")
            return version
    raise ValueError(
        "plugin/pyproject.toml must use an exact dead-letter==X.Y.Z (<0.6.0) "
        "or dead-letter[mcp]==X.Y.Z (>=0.6.0) pin"
    )


def utc_timestamp(value: str) -> datetime:
    """Require an absolute RFC 3339 UTC timestamp, not a local date or duration."""
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", value):
        raise ValueError("registry --exclude-newer must be an RFC 3339 Z timestamp")
    return datetime.fromisoformat(value)


def registry_cutoff(release: dict) -> str:
    """Select the first UTC minute strictly after the last PyPI artifact upload."""
    files = release["urls"]
    if not files:
        raise ValueError("PyPI release has no files for the registry cutoff")
    latest = max(utc_timestamp(item["upload_time_iso_8601"]) for item in files)
    cutoff = latest.replace(second=0, microsecond=0) + timedelta(minutes=1)
    return cutoff.strftime("%Y-%m-%dT%H:%M:00Z")


def plugin_lock(sources: dict[str, str], pin: str, *, locked: bool = True) -> None:
    """The plugin's uv project must declare, and its lock resolve, the launcher pin."""
    project = tomllib.loads(sources["plugin/pyproject.toml"])
    if project["project"]["name"] != "dead-letter-plugin" or project.get("tool", {}).get("uv", {}).get("package") is not False:
        raise ValueError("plugin/pyproject.toml must be the unpackaged dead-letter-plugin project")
    expected_req = plugin_requirement(pin)
    if project["project"]["dependencies"] != [expected_req]:
        raise ValueError(f"plugin/pyproject.toml dependency must be exactly {expected_req}")
    if not locked:
        return
    packages = tomllib.loads(sources["plugin/uv.lock"])["package"]
    root = one([p for p in packages if p["name"] == "dead-letter-plugin"], "plugin lock root")
    if root.get("source") != {"virtual": "."}:
        raise ValueError("plugin/uv.lock must contain the virtual dead-letter-plugin root")
    locked_package = one([p for p in packages if p["name"] == "dead-letter"], "plugin lock dead-letter entry")
    if locked_package.get("source") != {"registry": "https://pypi.org/simple"} or locked_package["version"] != pin:
        raise ValueError(f"plugin/uv.lock must lock PyPI dead-letter {pin}; run uv lock --upgrade --directory plugin")
    root_deps = [d for d in root.get("dependencies", []) if isinstance(d, dict) and d.get("name") == "dead-letter"]
    if requires_mcp_extra(pin):
        dep = one(root_deps, "plugin lock dead-letter dependency")
        if dep.get("extra") != ["mcp"]:
            raise ValueError(
                f"plugin/uv.lock must activate the [mcp] extra for dead-letter {pin}; "
                "run uv lock --upgrade --directory plugin"
            )
        requires_dist = root.get("metadata", {}).get("requires-dist")
        if not isinstance(requires_dist, list):
            raise ValueError(
                f"plugin/uv.lock metadata must record requires-dist for dead-letter[mcp]=={pin}; "
                "run uv lock --upgrade --directory plugin"
            )
        dist = one(
            [d for d in requires_dist if isinstance(d, dict) and d.get("name") == "dead-letter"],
            "plugin lock requires-dist dead-letter entry",
        )
        if dist.get("extras") != ["mcp"] or dist.get("specifier") != f"=={pin}":
            raise ValueError(
                f"plugin/uv.lock metadata must record dead-letter[mcp]=={pin}; "
                "run uv lock --upgrade --directory plugin"
            )
        package_names = {p.get("name") for p in packages}
        for required_pkg in ("mcp", "anyio", "pyyaml"):
            if required_pkg not in package_names:
                raise ValueError(
                    f"plugin/uv.lock for dead-letter {pin} is missing required [mcp] package {required_pkg!r}"
                )
    else:
        for dep in root_deps:
            if dep.get("extra"):
                raise ValueError(f"plugin/uv.lock for pre-split dead-letter {pin} must not activate extras")


def check(sources: dict[str, str], *, locked: bool = True) -> dict[str, str]:
    """Fail closed on drift; a deliberately older exact plugin pin is allowed."""
    project = tomllib.loads(sources["pyproject.toml"])["project"]
    version = stable(project["version"])
    if project["name"] != "dead-letter":
        raise ValueError("unexpected project name")
    observed: dict[str, str] = {}
    lock = tomllib.loads(sources["uv.lock"])
    local = one([p for p in lock["package"] if p["name"] == "dead-letter"], "dead-letter lock entry")
    if local.get("source") != {"editable": "."}:
        raise ValueError("uv.lock must contain the editable root project")
    observed["uv.lock"] = local["version"]
    assignments = [node.value for node in ast.parse(sources["src/dead_letter/__init__.py"]).body
                   if isinstance(node, ast.Assign)
                   and any(isinstance(t, ast.Name) and t.id == "__version__" for t in node.targets)]
    observed["__version__"] = ast.literal_eval(one(assignments, "__version__ assignment"))
    server = json.loads(sources["server.json"])
    if server["name"] != SERVER:
        raise ValueError("unexpected MCP Registry identity")
    observed["server.json"] = server["version"]
    for kind in ("pypi", "mcpb"):
        package = one([p for p in server["packages"] if p["registryType"] == kind], kind)
        observed[f"server.json {kind}"] = package["version"]
        if kind == "pypi":
            runtime = one([a for a in package["runtimeArguments"] if a.get("name") == "--from"], "registry --from")
            if runtime["value"] != f"dead-letter[mcp]=={version}":
                raise ValueError("server.json PyPI runtime pin does not match package")
            cutoff = one([a for a in package["runtimeArguments"] if a.get("name") == "--exclude-newer"], "registry --exclude-newer")
            if cutoff.get("type") != "named":
                raise ValueError("registry --exclude-newer must be a named argument")
            utc_timestamp(cutoff.get("value"))
        else:
            expected = f"{ASSET_ROOT}/v{version}/dead-letter-mcp-{version}.mcpb"
            if package["identifier"] != expected:
                raise ValueError("server.json MCPB asset URL does not match package")
            if package["fileSha256"] != "0" * 64:
                raise ValueError("source server.json must use the MCPB build-time hash placeholder")
    if any(p["registryType"] == "oci" for p in server["packages"]):
        raise ValueError("OCI belongs in verified release metadata, not the source template")
    observed["mcpb/manifest.json"] = json.loads(sources["mcpb/manifest.json"])["version"]
    bundle = tomllib.loads(sources["mcpb/pyproject.toml"])["project"]
    observed["mcpb/pyproject.toml"] = bundle["version"]
    if bundle["dependencies"] != [f"dead-letter[mcp]=={version}"]:
        raise ValueError("MCPB dependency must exactly match package")
    entries = json.loads(sources[".well-known/ard.json"])["entries"]
    if len(entries) != 2:
        raise ValueError("expected MCP and portable-skill ARD entries; update release policy for new entries")
    for index, entry in enumerate(entries):
        observed[f"ARD entry {index}"] = entry["version"]
    errors = [f"{key}: {value!r} != {version}" for key, value in observed.items() if value != version]
    if errors:
        raise ValueError("release metadata drift:\n" + "\n".join(errors))
    plugin = stable(json.loads(sources["plugin/.claude-plugin/plugin.json"])["version"])
    launcher = json.loads(sources["plugin/.mcp.json"])["mcpServers"]["dead-letter"]
    if (launcher.get("command") != PLUGIN_LAUNCHER["command"] or launcher.get("args") != PLUGIN_LAUNCHER["args"]
            or set(launcher) != {"command", "args", "env"}):
        raise ValueError(
            "plugin/.mcp.json must launch uv run --frozen --isolated --project ${CLAUDE_PLUGIN_ROOT} dead-letter-mcp"
        )
    if launcher["env"] != plugin_environment():
        raise ValueError(f"plugin/.mcp.json env must be exactly {plugin_environment()} for plugin {plugin}")
    if sources.get("plugin/.python-version", "").strip() != "3.12":
        raise ValueError("plugin/.python-version must pin Python 3.12")
    pin = launcher_pin(tomllib.loads(sources["plugin/pyproject.toml"]))
    plugin_lock(sources, pin, locked=locked)
    return {"package": version, "plugin": plugin, "plugin_pin": pin}


def check_tag(versions: dict[str, str], tag: str, *, plugin: bool = False) -> None:
    prefix, key = ("plugin-v", "plugin") if plugin else ("v", "package")
    if not tag.startswith(prefix) or stable(tag[len(prefix):]) != versions[key]:
        raise ValueError(f"tag {tag!r} does not match {key} version {versions[key]}")


def replace_once(text: str, pattern: str, replacement: str) -> str:
    result, count = re.subn(pattern, lambda _: replacement, text, flags=re.MULTILINE)
    if count != 1:
        raise ValueError(f"expected one editable field for {pattern!r}, found {count}")
    return result


def project_version(text: str, version: str) -> str:
    match = re.search(r"(?ms)^\[project\]\n.*?(?=^\[|\Z)", text)
    if match is None:
        raise ValueError("missing [project] section")
    section = replace_once(match[0], r'^version = "[^"\n]+"$', f'version = "{version}"')
    return text[:match.start()] + section + text[match.end():]


def encode(data: dict) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def prepare(sources: dict[str, str], version: str) -> dict[str, str]:
    """Return a complete proposed change, without I/O or changelog fabrication.

    The plugin is never adopted here: its uv.lock can only resolve a package
    already on PyPI. Use prepare_plugin after publication.
    """
    current = check(sources)
    newer(version, current["package"])
    result = dict(sources)
    result["pyproject.toml"] = project_version(sources["pyproject.toml"], version)
    result["mcpb/pyproject.toml"] = project_version(sources["mcpb/pyproject.toml"], version).replace(
        f'dead-letter[mcp]=={current["package"]}', f"dead-letter[mcp]=={version}")
    result["src/dead_letter/__init__.py"] = replace_once(
        sources["src/dead_letter/__init__.py"], r'''^__version__ = ["'][^"'\n]+["']$''', f'__version__ = "{version}"')
    blocks = list(re.finditer(r"(?ms)^\[\[package\]\]\n.*?(?=^\[\[package\]\]|\Z)", sources["uv.lock"]))
    block = one([b for b in blocks if tomllib.loads(b[0])["package"][0]["name"] == "dead-letter"], "editable lock block")
    updated = replace_once(block[0], r'^version = "[^"\n]+"$', f'version = "{version}"')
    result["uv.lock"] = sources["uv.lock"][:block.start()] + updated + sources["uv.lock"][block.end():]
    server = json.loads(sources["server.json"])
    server["version"] = version
    for package in server["packages"]:
        package["version"] = version
        if package["registryType"] == "pypi":
            for argument in package["runtimeArguments"]:
                if argument.get("name") == "--from":
                    argument["value"] = f"dead-letter[mcp]=={version}"
        elif package["registryType"] == "mcpb":
            package["identifier"] = f"{ASSET_ROOT}/v{version}/dead-letter-mcp-{version}.mcpb"
            package["fileSha256"] = "0" * 64
    result["server.json"] = encode(server)
    # Edit the bundle manifest textually: re-encoding would reflow its inline
    # arrays and bury the version bump in formatting churn.
    result["mcpb/manifest.json"] = replace_once(
        sources["mcpb/manifest.json"], r'^  "version": "[^"\n]+",$', f'  "version": "{version}",')
    ard = json.loads(sources[".well-known/ard.json"])
    for entry in ard["entries"]:
        entry["version"] = version
    result[".well-known/ard.json"] = encode(ard)
    check(result)
    return result


def prepare_plugin(sources: dict[str, str], plugin_version: str, pin: str | None = None) -> dict[str, str]:
    """Propose a plugin asset version and exact package pin; the lock is regenerated separately."""
    current = check(sources)
    newer(plugin_version, current["plugin"])
    pin = stable(pin or current["package"])
    result = dict(sources)
    plugin = json.loads(sources["plugin/.claude-plugin/plugin.json"])
    plugin["version"] = plugin_version
    result["plugin/.claude-plugin/plugin.json"] = encode(plugin)
    result["plugin/pyproject.toml"] = replace_once(
        sources["plugin/pyproject.toml"],
        r'^dependencies = \["dead-letter(?:\[mcp\])?==[^"\n]+"\]$',
        f'dependencies = ["{plugin_requirement(pin)}"]',
    )
    check(result, locked=False)
    return result


def promote_changelog(changelog: str, version: str, release_date: str) -> str:
    """Promote non-empty `## [Unreleased]` notes into a dated `## [X.Y.Z] - YYYY-MM-DD` section."""
    stable(version)
    try:
        parsed = date.fromisoformat(release_date)
    except ValueError:
        raise ValueError(f"expected YYYY-MM-DD release date, got {release_date!r}") from None
    if parsed.isoformat() != release_date:
        raise ValueError(f"expected YYYY-MM-DD release date, got {release_date!r}")
    if re.search(rf"^## \[{re.escape(version)}\](?:\s|$)", changelog, re.MULTILINE):
        raise ValueError(f"CHANGELOG.md already has a section for {version}")
    matches = list(re.finditer(r"^## \[Unreleased\][ \t]*\n", changelog, re.MULTILINE))
    if len(matches) != 1:
        raise ValueError(f"expected exactly one `## [Unreleased]` section in CHANGELOG.md, found {len(matches)}")
    unreleased = matches[0]
    next_section = re.search(r"^## \[", changelog[unreleased.end():], re.MULTILINE)
    body = changelog[unreleased.end(): unreleased.end() + next_section.start()] if next_section else changelog[unreleased.end():]
    meaningful = [line for line in body.splitlines() if line.strip() and not line.strip().startswith("### ")]
    if not meaningful:
        raise ValueError("CHANGELOG.md `## [Unreleased]` has no release entries to promote")
    replacement = f"## [Unreleased]\n\n## [{version}] - {release_date}\n"
    return changelog[:unreleased.start()] + replacement + changelog[unreleased.end():]


def patch(before: dict[str, str], after: dict[str, str], extra: tuple[str, ...] = ()) -> str:
    names = (*FILES, *(name for name in extra if name not in FILES))
    return "".join("".join(difflib.unified_diff(before[name].splitlines(keepends=True),
                   after[name].splitlines(keepends=True), fromfile=f"a/{name}", tofile=f"b/{name}"))
                   for name in names if before[name] != after[name])


def fetch_json(url: str, accept: str = "application/json") -> dict:
    request = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "dead-letter-release-check"})
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.load(response)


def uv_resolves(version: str) -> bool:
    """Confirm uv's resolver sees dead-letter[mcp]==<version> without cache."""
    stable(version)
    uv = shutil.which("uv")
    if uv is None:
        raise ValueError("uv is required for --check-uv PyPI readiness verification")
    completed = subprocess.run(
        [uv, "pip", "compile", "--no-cache", "--refresh", "--python-version", "3.12", "-"],
        input=f"dead-letter[mcp]=={version}\n",
        text=True,
        capture_output=True,
        timeout=120,
        check=False,
    )
    return completed.returncode == 0


def pypi_ready(version: str, *, check_uv: bool = False) -> bool:
    stable(version)
    release = fetch_json(f"https://pypi.org/pypi/dead-letter/{version}/json")
    index = fetch_json("https://pypi.org/simple/dead-letter/", "application/vnd.pypi.simple.v1+json")
    indexed = (release.get("info", {}).get("version") == version
               and any(not item.get("yanked", False) for item in release.get("urls", []))
               and version in index.get("versions", []))
    if not indexed:
        return False
    return uv_resolves(version) if check_uv else True


def wait_pypi(version: str, attempts: int = 60, interval: float = 10, *, check_uv: bool = False) -> None:
    stable(version)
    if not 1 <= attempts <= 60 or not 0 <= interval <= 60:
        raise ValueError("attempts must be 1..60 and interval 0..60 seconds")
    if check_uv and shutil.which("uv") is None:
        raise ValueError("uv is required for --check-uv PyPI readiness verification")
    for attempt in range(attempts):
        try:
            if pypi_ready(version, check_uv=check_uv):
                suffix = " and uv resolves dead-letter[mcp]" if check_uv else ""
                print(f"PyPI JSON API and simple index serve dead-letter {version}{suffix}")
                return
        except (urllib.error.URLError, OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
            pass
        if attempt + 1 < attempts:
            time.sleep(interval)
    raise ValueError(f"PyPI did not serve an unyanked dead-letter {version} on both indexes")


def upload_assets(tag: str, paths: list[Path]) -> None:
    """Upload missing assets, reuse identical bytes, never replace a release asset."""
    if not tag.startswith("v"):
        raise ValueError("assets require a package release tag")
    stable(tag[1:])
    if not paths or len({p.name for p in paths}) != len(paths):
        raise ValueError("provide distinct release asset filenames")
    for path in paths:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", path.name) or not path.is_file():
            raise ValueError(f"invalid asset: {path}")
    repo = "BigCactusLabs/dead-letter"
    response = subprocess.run(["gh", "release", "view", tag, "--repo", repo, "--json", "assets"],
                              check=True, capture_output=True, text=True, timeout=60)
    existing = {item["name"] for item in json.loads(response.stdout)["assets"]}
    missing = []
    with tempfile.TemporaryDirectory(prefix="dead-letter-assets-") as temporary:
        for path in paths:
            if path.name not in existing:
                missing.append(path)
                continue
            subprocess.run(["gh", "release", "download", tag, "--repo", repo,
                            "--pattern", path.name, "--dir", temporary], check=True, timeout=120)
            downloaded = Path(temporary) / path.name
            if hashlib.sha256(downloaded.read_bytes()).digest() != hashlib.sha256(path.read_bytes()).digest():
                raise ValueError(f"refusing to replace published asset {path.name}; recover the original or cut a new release")
    # Compare all existing assets before making any remote change. Concurrent
    # creation fails safely: gh upload does not receive --clobber.
    if missing:
        subprocess.run(["gh", "release", "upload", tag, "--repo", repo,
                        *[str(path.resolve()) for path in missing]], check=True, timeout=120)


def _enable_script_imports() -> None:
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    sys.dont_write_bytecode = True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    commands = parser.add_subparsers(dest="command", required=True)
    verify = commands.add_parser("check", help="read-only source metadata and optional tag checks")
    tag = verify.add_mutually_exclusive_group()
    tag.add_argument("--tag")
    tag.add_argument("--plugin-tag")
    prep = commands.add_parser("prepare", help="print a proposed version-sync and changelog patch; write nothing")
    prep.add_argument("version")
    prep_cl = prep.add_mutually_exclusive_group()
    prep_cl.add_argument("--date", help="YYYY-MM-DD release date for promoting CHANGELOG.md ## [Unreleased] (default: today)")
    prep_cl.add_argument("--no-changelog", action="store_true", help="omit CHANGELOG.md promotion from the patch")
    prep_plugin = commands.add_parser("prepare-plugin", help="print a proposed plugin version/pin patch; write nothing")
    prep_plugin.add_argument("version")
    prep_plugin.add_argument("--pin", help="exact published package version (default: current package)")
    notes = commands.add_parser("release-notes", help="extract a dated CHANGELOG.md section with absolute release links")
    notes.add_argument("version")
    notes.add_argument("--commit", help="read CHANGELOG.md and verify link targets at this 40-char commit SHA")
    notes.add_argument("--output", type=Path, help="write notes to this path outside the repository instead of stdout")
    notes.add_argument("--verify-links", action="store_true", help="verify rewritten repo-relative link targets exist in --root")
    cut = commands.add_parser("cut", help="verify a reviewed main commit and cut vX.Y.Z (dry-run unless --publish)")
    cut.add_argument("version")
    cut.add_argument("--commit", required=True, help="exact 40-character lowercase hex commit SHA on origin/main")
    cut.add_argument("--publish", action="store_true", help="tag, push refs/tags/vX.Y.Z, and create the GitHub release")
    cut.add_argument("--no-fetch", action="store_true", help="skip git fetch and remote tag check (dry-run only)")
    cut.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    cut_plug = commands.add_parser("cut-plugin", help="verify a reviewed main commit and cut plugin-vA.B.C (dry-run unless --publish)")
    cut_plug.add_argument("version")
    cut_plug.add_argument("--commit", required=True, help="exact 40-character lowercase hex commit SHA on origin/main")
    cut_plug.add_argument("--publish", action="store_true", help="wait for PyPI pin, tag, and push refs/tags/plugin-vA.B.C")
    cut_plug.add_argument("--no-fetch", action="store_true", help="skip git fetch and remote tag check (dry-run only)")
    cut_plug.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    wait = commands.add_parser("wait-pypi", help="bounded, read-only live availability check")
    wait.add_argument("version")
    wait.add_argument("--check-uv", action="store_true", help="also verify uv resolves dead-letter[mcp]==<version> without cache")
    assets = commands.add_parser("upload-assets", help="publish missing assets; reject replacement with different bytes")
    assets.add_argument("tag")
    assets.add_argument("paths", type=Path, nargs="+")
    status = commands.add_parser("status", help="read-only cross-channel release evidence; never repair or retry")
    status.add_argument("--version", required=True)
    status_fmt = status.add_mutually_exclusive_group()
    status_fmt.add_argument("--json", action="store_true")
    status_fmt.add_argument("--markdown", action="store_true", help="render the 9-row release completion ledger as Markdown")
    status_evidence = status.add_mutually_exclusive_group()
    status_evidence.add_argument("--checksums", type=Path, help="original build SHA256SUMS, not regenerated from PyPI")
    status_evidence.add_argument(
        "--from-run",
        nargs="?",
        const="auto",
        metavar="RUN_ID",
        help="download original python-package-<sha>/SHA256SUMS from the release.yml Actions run (default: auto-discover)",
    )
    status.add_argument("--oci-digest", help="expected sha256 index digest from the release ledger")
    brew = commands.add_parser("homebrew-prepare", help="print a reviewed tap preparation plan; no unattended publish")
    brew.add_argument("--version", required=True)
    brew.add_argument("--checksums", required=True, type=Path)
    brew.add_argument("--tap", type=Path)
    brew.add_argument("--output-dir", type=Path, help="new external review packet directory; reuse only for --open-pr")
    operations = brew.add_mutually_exclusive_group()
    operations.add_argument("--write", action="store_true", help="edit only the formula in a clean preparation branch")
    operations.add_argument("--open-pr", action="store_true", help="commit/push reviewed formula and open a draft PR; never merge")
    brew.add_argument("--reviewed-diff-sha256", help="explicit approval of an existing preparation packet's patch")
    brew_verify = commands.add_parser("homebrew-verify", help="run the native macOS Homebrew install and acceptance checklist")
    brew_verify.add_argument("--version", help="expected dead-letter version reported by doctor --json")
    brew_verify.add_argument("--reinstall", action="store_true", help="force brew reinstall --build-from-source")
    brew_verify.add_argument("--skip-install", action="store_true", help="skip brew fetch and brew install/reinstall")
    brew_verify.add_argument("--fixture", type=Path, help="optional .eml fixture path for synthetic conversion")
    brew_verify_fmt = brew_verify.add_mutually_exclusive_group()
    brew_verify_fmt.add_argument("--json", action="store_true", help="emit JSON report")
    brew_verify_fmt.add_argument("--markdown", action="store_true", help="emit GitHub PR checklist Markdown")
    args = parser.parse_args(argv)
    try:
        if args.command in {"release-notes", "cut", "cut-plugin"}:
            _enable_script_imports()
            import release_cut
            if args.command == "release-notes":
                _, rendered, _ = release_cut.render_release_notes(
                    args.root,
                    args.version,
                    stable_check=stable,
                    commit=args.commit,
                    output=args.output,
                    verify_links=args.verify_links,
                )
                if args.output is None:
                    print(rendered, end="")
                return 0
            if args.command == "cut":
                report = release_cut.cut_package(
                    args.root,
                    args.version,
                    args.commit,
                    files=FILES,
                    stable_check=stable,
                    check_sources=check,
                    check_tag=check_tag,
                    publish=args.publish,
                    no_fetch=args.no_fetch,
                )
            else:
                report = release_cut.cut_plugin(
                    args.root,
                    args.version,
                    args.commit,
                    files=FILES,
                    stable_check=stable,
                    check_sources=check,
                    check_tag=check_tag,
                    wait_pypi=wait_pypi,
                    publish=args.publish,
                    no_fetch=args.no_fetch,
                )
            print(release_cut.format_cut_report(report, as_json=args.json), end="")
            return 0
        if args.command in {"status", "homebrew-prepare", "homebrew-verify"}:
            _enable_script_imports()
            if args.command == "homebrew-verify":
                if args.version is not None:
                    stable(args.version)
                from homebrew_verify import execute
                return execute(args)
            stable(args.version)
            if args.command == "homebrew-prepare":
                from homebrew_prepare import execute
                return execute(args)
            from release_evidence import read_checksums
            from release_status import collect, fetch_run_checksums, print_report
            run_info = None
            if args.from_run is not None:
                recorded, run_info = fetch_run_checksums(args.version, args.from_run)
            elif args.checksums:
                recorded = read_checksums(args.checksums, args.version)
            else:
                recorded = None
            report = collect(args.version, checksums=recorded, expected_oci=args.oci_digest)
            print_report(report, as_json=args.json, as_markdown=args.markdown, run_info=run_info)
            return report["exit_code"]
        if args.command == "upload-assets":
            upload_assets(args.tag, args.paths)
            return 0
        if args.command == "wait-pypi":
            wait_pypi(args.version, check_uv=args.check_uv)
            return 0
        sources = read_sources(args.root)
        versions = check(sources)
        if args.command == "prepare":
            proposed = prepare(sources, args.version)
            extra: tuple[str, ...] = ()
            before_files = dict(sources)
            after_files = dict(proposed)
            if not args.no_changelog:
                changelog_before = (args.root / "CHANGELOG.md").read_text(encoding="utf-8")
                release_date = args.date or date.today().isoformat()
                before_files["CHANGELOG.md"] = changelog_before
                after_files["CHANGELOG.md"] = promote_changelog(changelog_before, args.version, release_date)
                extra = ("CHANGELOG.md",)
            print(patch(before_files, after_files, extra=extra), end="")
            note = ("Review/apply this patch, finalize CHANGELOG.md, then run uv lock --check and release.py check --tag."
                    if args.no_changelog
                    else "Review/apply this patch, verify the promoted CHANGELOG.md entry, then run uv lock --check and release.py check --tag.")
            print(note, file=sys.stderr)
            return 0
        if args.command == "prepare-plugin":
            proposed = prepare_plugin(sources, args.version, args.pin)
            print(patch(sources, proposed), end="")
            print("Review/apply this patch, run uv lock --upgrade --directory plugin (the pin must be on PyPI), "
                  "then smoke_plugin_launcher.py and release.py check --plugin-tag.", file=sys.stderr)
            return 0
        if args.tag or args.plugin_tag:
            check_tag(versions, args.tag or args.plugin_tag, plugin=bool(args.plugin_tag))
        if args.tag:
            changelog = (args.root / "CHANGELOG.md").read_text(encoding="utf-8")
            if not re.search(rf"^## \[{re.escape(versions['package'])}\] - \d{{4}}-\d{{2}}-\d{{2}}$", changelog, re.MULTILINE):
                raise ValueError("package release needs a dated CHANGELOG.md entry")
        print(json.dumps(versions, sort_keys=True))
        if versions["plugin_pin"] != versions["package"]:
            print("WARNING: plugin intentionally pins a different package; record adoption or deferral in release checklist.", file=sys.stderr)
        return 0
    except (OSError, ValueError, KeyError, TypeError, IndexError, SyntaxError, subprocess.SubprocessError) as error:
        print(f"release check: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
