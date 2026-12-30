"""Structural tests for the dead-letter MCPB bundle source."""

import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
MCPB_ROOT = REPO_ROOT / "mcpb"
VERSION_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
# MCP tools each published package exposes, recorded at the versions where the
# tool list changes. Routine releases inherit the latest breakpoint <= version;
# any new tool still requires updating TOOL_HISTORY and mcpb/manifest.json.
TOOL_HISTORY: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "0.4.0",
        (
            "convert_eml",
            "convert_eml_to_bundle",
            "convert_directory",
            "get_diagnostics",
        ),
    ),
    # convert_mbox (#145) first ships in 0.4.5.
    (
        "0.4.5",
        (
            "convert_eml",
            "convert_eml_to_bundle",
            "convert_directory",
            "convert_mbox",
            "get_diagnostics",
        ),
    ),
)
# Tools on main but not yet in any release. A new tool is listed here until
# the release that ships it moves it into TOOL_HISTORY and mcpb/manifest.json.
UNRELEASED_TOOLS: set[str] = set()

sys.path.insert(0, str(REPO_ROOT / "scripts"))

import build_mcpb  # noqa: E402
from build_mcpb import VersionMismatch, check_versions  # noqa: E402


def _parse_version(version: str) -> tuple[int, int, int]:
    match = VERSION_RE.fullmatch(version)
    if match is None:
        raise ValueError(f"expected X.Y.Z version, got {version!r}")
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def shipped_tools_for(version: str) -> list[str]:
    """Return the MCP tools shipped in `version` from the latest breakpoint <= version."""
    target = _parse_version(version)
    matched: tuple[str, ...] | None = None
    previous: tuple[int, int, int] | None = None
    for breakpoint_version, tools in TOOL_HISTORY:
        parsed = _parse_version(breakpoint_version)
        if previous is not None and parsed <= previous:
            raise ValueError(f"TOOL_HISTORY is not strictly increasing at {breakpoint_version!r}")
        previous = parsed
        if parsed <= target:
            matched = tools
    if matched is None:
        earliest = TOOL_HISTORY[0][0] if TOOL_HISTORY else "0.4.0"
        raise ValueError(f"no MCP tool history for version {version!r} (< {earliest})")
    return list(matched)


def load_manifest() -> dict:
    return json.loads((MCPB_ROOT / "manifest.json").read_text(encoding="utf-8"))


def load_toml(path: Path) -> dict:
    with path.open("rb") as handle:
        return tomllib.load(handle)


def package_version() -> str:
    return load_toml(REPO_ROOT / "pyproject.toml")["project"]["version"]


def test_manifest_parses_and_declares_uv_server():
    manifest = load_manifest()

    assert manifest["manifest_version"] == "0.4"
    assert manifest["name"] == "dead-letter-mcp"
    assert manifest["author"]["name"] == "Big Cactus Labs"

    server = manifest["server"]
    assert server["type"] == "uv"
    entry_point = MCPB_ROOT / server["entry_point"]
    assert entry_point.is_file(), f"missing {entry_point}"

    args = server["mcp_config"]["args"]
    assert server["mcp_config"]["command"] == "uv"
    assert "${__dirname}" in args, (
        "mcp_config args must locate the bundle via ${__dirname}"
    )
    assert args[-1] == server["entry_point"]


def test_manifest_version_matches_package():
    assert load_manifest()["version"] == package_version()


def test_bundle_pins_the_exact_package_version():
    project = load_toml(MCPB_ROOT / "pyproject.toml")["project"]
    version = package_version()

    assert project["version"] == version
    assert project["dependencies"] == [f"dead-letter[mcp]=={version}"]


def test_python_requirements_agree_on_3_12():
    manifest = load_manifest()
    project = load_toml(MCPB_ROOT / "pyproject.toml")["project"]

    assert project["requires-python"].startswith(">=3.12")
    assert manifest["compatibility"]["runtimes"]["python"].startswith(">=3.12")
    assert (MCPB_ROOT / ".python-version").read_text(encoding="utf-8").strip() == "3.12"


def pinned_package_version() -> str:
    (dependency,) = load_toml(MCPB_ROOT / "pyproject.toml")["project"]["dependencies"]
    return dependency.split("==", 1)[1]


def test_manifest_tools_match_the_pinned_runtime():
    """The default bundle installs the pinned PyPI package; list its tools only.

    Routine patch/minor releases inherit the latest breakpoint in TOOL_HISTORY;
    any new tool must still be added to TOOL_HISTORY and mcpb/manifest.json in
    the release that ships it.
    """
    pinned = pinned_package_version()
    expected_tools = shipped_tools_for(pinned)
    manifest_tools = [tool["name"] for tool in load_manifest()["tools"]]
    assert manifest_tools == expected_tools
    assert not (UNRELEASED_TOOLS & set(expected_tools)), (
        "UNRELEASED_TOOLS must not overlap tools already recorded in TOOL_HISTORY"
    )
    assert not (UNRELEASED_TOOLS & set(manifest_tools)), (
        "UNRELEASED_TOOLS must not be listed in mcpb/manifest.json until released"
    )
    assert all(tool["description"].strip() for tool in load_manifest()["tools"])


def test_checkout_tools_cover_the_manifest_with_only_unreleased_extras():
    from dead_letter.backend.mcp_server import mcp

    manager = getattr(mcp, "_tool_manager", None)
    registered = getattr(manager, "_tools", None)
    if registered is None:
        pytest.skip(
            "MCP server does not expose a synchronous tool registry to introspect"
        )
    declared = {tool["name"] for tool in load_manifest()["tools"]}
    assert declared <= set(registered)
    assert set(registered) - declared <= UNRELEASED_TOOLS


def test_bundle_smoke_compares_runtime_with_manifest():
    import smoke_mcpb

    published = set(shipped_tools_for(pinned_package_version()))
    # With no unreleased tools, a placeholder keeps the ahead/behind cases real.
    ahead = UNRELEASED_TOOLS or {"unreleased_placeholder_tool"}
    checkout = published | ahead
    assert smoke_mcpb.compare_tools(published, published, local_source=False) == set()
    # A published bundle whose runtime and manifest disagree fails either way.
    with pytest.raises(smoke_mcpb.SmokeFailure):
        smoke_mcpb.compare_tools(checkout, published, local_source=False)
    with pytest.raises(smoke_mcpb.SmokeFailure):
        smoke_mcpb.compare_tools(published, checkout, local_source=False)
    # A local-source bundle may run ahead of the manifest, never behind it.
    assert smoke_mcpb.compare_tools(checkout, published, local_source=True) == ahead
    with pytest.raises(smoke_mcpb.SmokeFailure):
        smoke_mcpb.compare_tools(published - {"get_diagnostics"}, published, local_source=True)


@pytest.mark.parametrize("local", [False, True])
def test_bundle_smoke_detects_local_source_bundles(tmp_path, local):
    import smoke_mcpb

    pyproject = (MCPB_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    if local:
        pyproject += '\n[tool.uv.sources]\ndead-letter = { path = "/checkout", editable = true }\n'
    (tmp_path / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    assert smoke_mcpb.is_local_source(tmp_path) is local


def test_check_versions_accepts_the_committed_sources():
    check_versions(
        package_version(),
        load_manifest(),
        load_toml(MCPB_ROOT / "pyproject.toml"),
    )


def test_check_versions_rejects_a_mismatched_version():
    manifest = load_manifest()
    manifest["version"] = "9.9.9"

    with pytest.raises(VersionMismatch) as error:
        check_versions(
            package_version(),
            manifest,
            load_toml(MCPB_ROOT / "pyproject.toml"),
        )

    assert "9.9.9" in str(error.value)


def test_check_versions_rejects_a_loose_dependency_pin():
    bundle_project = load_toml(MCPB_ROOT / "pyproject.toml")
    bundle_project["project"]["dependencies"] = ["dead-letter[mcp]"]

    with pytest.raises(VersionMismatch) as error:
        check_versions(package_version(), load_manifest(), bundle_project)

    assert "must pin" in str(error.value)


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("0.4.0", ["convert_eml", "convert_eml_to_bundle", "convert_directory", "get_diagnostics"]),
        ("0.4.4", ["convert_eml", "convert_eml_to_bundle", "convert_directory", "get_diagnostics"]),
        ("0.4.5", ["convert_eml", "convert_eml_to_bundle", "convert_directory", "convert_mbox", "get_diagnostics"]),
        ("0.4.13", ["convert_eml", "convert_eml_to_bundle", "convert_directory", "convert_mbox", "get_diagnostics"]),
        ("0.4.14", ["convert_eml", "convert_eml_to_bundle", "convert_directory", "convert_mbox", "get_diagnostics"]),
    ],
)
def test_shipped_tools_for_resolves_breakpoints(version, expected):
    assert shipped_tools_for(version) == expected


@pytest.mark.parametrize("version", ["0.3.9", "0.0.1", "v0.4.5", "0.4"])
def test_shipped_tools_for_rejects_pre_history_or_invalid_versions(version):
    with pytest.raises(ValueError):
        shipped_tools_for(version)


def test_lock_staged_bundle_retries_transient_pypi_lag(tmp_path, monkeypatch, capsys):
    calls: list[list[str]] = []
    sleeps: list[float] = []
    lag_stderr = (
        "× No solution found when resolving dependencies:\n"
        "  ╰─▶ Because there is no version of dead-letter[mcp]==0.4.14...\n"
    )

    def fake_run(command, **kwargs):
        calls.append(command)
        if len(calls) < 3:
            return subprocess.CompletedProcess(command, 1, stdout="", stderr=lag_stderr)
        return subprocess.CompletedProcess(command, 0, stdout="Resolved 10 packages\n", stderr="")

    monkeypatch.setattr(build_mcpb.shutil, "which", lambda name: "/usr/bin/uv")
    monkeypatch.setattr(build_mcpb.subprocess, "run", fake_run)
    monkeypatch.setattr(build_mcpb.time, "sleep", sleeps.append)

    build_mcpb.lock_staged_bundle(tmp_path, local_source=None, attempts=4, interval=5.0)

    assert len(calls) == 3
    assert all(call[-2:] == ["--refresh-package", "dead-letter"] for call in calls)
    assert sleeps == [5.0, 5.0]
    captured = capsys.readouterr()
    assert "retrying in 5s" in captured.err


def test_lock_staged_bundle_does_not_retry_local_source_or_non_lag_errors(tmp_path, monkeypatch):
    calls: list[list[str]] = []
    sleeps: list[float] = []

    def fake_run(command, **kwargs):
        calls.append(command)
        if len(calls) == 1:
            return subprocess.CompletedProcess(
                command, 1, stdout="", stderr="no version of dead-letter[mcp]==0.4.14\n"
            )
        return subprocess.CompletedProcess(
            command, 2, stdout="", stderr="error: Failed to parse: `pyproject.toml`\n"
        )

    monkeypatch.setattr(build_mcpb.shutil, "which", lambda name: "/usr/bin/uv")
    monkeypatch.setattr(build_mcpb.subprocess, "run", fake_run)
    monkeypatch.setattr(build_mcpb.time, "sleep", sleeps.append)

    with pytest.raises(subprocess.CalledProcessError) as local_err:
        build_mcpb.lock_staged_bundle(tmp_path, local_source=tmp_path, attempts=4, interval=5.0)
    assert local_err.value.returncode == 1
    assert len(calls) == 1
    assert "--refresh-package" not in calls[0]
    assert sleeps == []

    with pytest.raises(subprocess.CalledProcessError) as syntax_err:
        build_mcpb.lock_staged_bundle(tmp_path, local_source=None, attempts=4, interval=5.0)
    assert syntax_err.value.returncode == 2
    assert len(calls) == 2
    assert calls[1][-2:] == ["--refresh-package", "dead-letter"]
    assert sleeps == []


def test_lock_staged_bundle_forwards_exclude_newer(tmp_path, monkeypatch):
    calls: list[list[str]] = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="Resolved 10 packages\n", stderr="")

    monkeypatch.setattr(build_mcpb.shutil, "which", lambda name: "/usr/bin/uv")
    monkeypatch.setattr(build_mcpb.subprocess, "run", fake_run)

    cutoff = "2026-12-26T00:00:00Z"
    build_mcpb.lock_staged_bundle(tmp_path, local_source=None, exclude_newer=cutoff)
    build_mcpb.lock_staged_bundle(tmp_path, local_source=None)

    assert len(calls) == 2
    assert calls[0][-2:] == ["--exclude-newer", cutoff]
    assert "--exclude-newer" not in calls[1]


def test_stage_bundle_writes_exclude_newer_to_staged_pyproject(tmp_path, monkeypatch):
    stage_dir = tmp_path / "stage"
    recorded: list[tuple[Path, str | None]] = []

    def fake_lock(target_dir, *, local_source, exclude_newer=None):
        recorded.append((target_dir, exclude_newer))

    monkeypatch.setattr(build_mcpb, "STAGE_DIR", stage_dir)
    monkeypatch.setattr(build_mcpb, "lock_staged_bundle", fake_lock)

    cutoff = "2026-12-29T00:00:00Z"
    build_mcpb.stage_bundle(local_source=None, exclude_newer=cutoff)
    staged = tomllib.loads((stage_dir / "pyproject.toml").read_text(encoding="utf-8"))
    assert staged["tool"]["uv"]["exclude-newer"] == cutoff
    assert staged["tool"]["uv"]["package"] is False
    assert recorded == [(stage_dir, cutoff)]

    build_mcpb.stage_bundle(local_source=None, exclude_newer=None)
    staged_plain = tomllib.loads((stage_dir / "pyproject.toml").read_text(encoding="utf-8"))
    assert "exclude-newer" not in staged_plain["tool"]["uv"]

    with pytest.raises(ValueError, match="invalid --exclude-newer"):
        build_mcpb.stage_bundle(local_source=None, exclude_newer='2026-12-29"\nbad=1')
