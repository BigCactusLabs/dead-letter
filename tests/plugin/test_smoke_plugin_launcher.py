"""Offline launcher expansion contracts; the CI smoke tests the actual runtime."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
SPEC = importlib.util.spec_from_file_location("smoke_plugin_launcher", ROOT / "scripts/smoke_plugin_launcher.py")
smoke = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(smoke)


def test_expands_plugin_tokens_without_splitting_arguments_or_modifying_manifest(tmp_path):
    plugin = tmp_path / "plugin with spaces"
    plugin.mkdir()
    data = tmp_path / "data dir"
    original = json.dumps({"mcpServers": {"dead-letter": {
        "command": "${CLAUDE_PLUGIN_ROOT}/bin/uv",
        "args": ["run", "--frozen", "--project", "${CLAUDE_PLUGIN_ROOT}", "dead-letter-mcp"],
        "env": {"UV_PROJECT_ENVIRONMENT": "${CLAUDE_PLUGIN_DATA}/venv-1.2.3"},
    }}})
    manifest = plugin / ".mcp.json"
    manifest.write_text(original)
    assert smoke.launcher_command(plugin, data) == (
        [f"{plugin}/bin/uv", "run", "--frozen", "--project", str(plugin), "dead-letter-mcp"],
        {"UV_PROJECT_ENVIRONMENT": f"{data}/venv-1.2.3"},
    )
    assert manifest.read_text() == original


def test_launcher_without_env_expands_to_empty_env(tmp_path):
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {"dead-letter": {"command": "uv", "args": ["run"]}}}))
    assert smoke.launcher_command(tmp_path, tmp_path / "data") == (["uv", "run"], {})


@pytest.mark.parametrize("value", [None, "", 12])
def test_invalid_launcher_argument_fails_before_spawning(tmp_path, value):
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {"dead-letter": {"command": "uv", "args": [value]}}}))
    with pytest.raises(smoke.SmokeFailure, match="nonempty strings"):
        smoke.launcher_command(tmp_path, tmp_path / "data")


@pytest.mark.parametrize("env", [{"UV_PROJECT_ENVIRONMENT": ""}, {"UV_PROJECT_ENVIRONMENT": 12}, {"": "x"}, ["x"]])
def test_invalid_launcher_env_fails_before_spawning(tmp_path, env):
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {"dead-letter": {
        "command": "uv", "args": ["run"], "env": env}}}))
    with pytest.raises(smoke.SmokeFailure, match="nonempty strings"):
        smoke.launcher_command(tmp_path, tmp_path / "data")


def test_project_environment_must_be_the_version_keyed_data_path(tmp_path):
    data = tmp_path / "data"
    assert smoke.project_environment({"UV_PROJECT_ENVIRONMENT": f"{data}/venv-1.2.3"}, data, "1.2.3") == data / "venv-1.2.3"
    for env in ({}, {"UV_PROJECT_ENVIRONMENT": f"{data}/venv-1.2.2"},
                {"UV_PROJECT_ENVIRONMENT": f"{tmp_path}/plugin/.venv"}):
        with pytest.raises(smoke.SmokeFailure, match="UV_PROJECT_ENVIRONMENT"):
            smoke.project_environment(env, data, "1.2.3")


@pytest.mark.parametrize("version", ["3.12.13", "3.12", "3.14.5", "3.120", "3.1", ""])
def test_project_environment_must_use_python_312(tmp_path, version):
    (tmp_path / "pyvenv.cfg").write_text(f"implementation = CPython\nversion_info = {version}\n")
    if version in {"3.12.13", "3.12"}:
        assert smoke.environment_python_version(tmp_path) == version
    else:
        with pytest.raises(smoke.SmokeFailure, match="expected 3.12"):
            smoke.environment_python_version(tmp_path)


def test_missing_project_environment_fails(tmp_path):
    with pytest.raises(smoke.SmokeFailure, match="no project environment"):
        smoke.environment_python_version(tmp_path / "venv-1.2.3")


def test_leftover_builds_are_reported_and_absent_builds_directory_is_clean(tmp_path):
    assert smoke.temporary_environments(tmp_path) == []
    builds = tmp_path / "builds-v0"
    builds.mkdir()
    assert smoke.temporary_environments(tmp_path) == []
    (builds / ".tmpABC").mkdir()
    assert smoke.temporary_environments(tmp_path) == [builds / ".tmpABC"]


def test_identity_changes_when_environment_is_rebuilt(tmp_path):
    config = tmp_path / "pyvenv.cfg"
    config.write_text("version_info = 3.12.13\n")
    first = smoke.identity(config)
    assert smoke.identity(config) == first
    config.unlink()
    config.write_text("version_info = 3.12.13\n")
    os.utime(config, ns=(first[2] + 1_000_000, first[2] + 1_000_000))
    assert smoke.identity(config) != first
