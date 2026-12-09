"""Smoke-test the shipped plugin launcher with a read-only copy and empty uv cache.

Speaks initialize / tools/list over stdio, checks the exact package version,
then closes stdin and checks clean exit. The project environment must be built
at the version-keyed path under a separate plugin data directory, and a second
launch must reuse it. Prints a JSON result. No Claude client, private mail, or
app dependencies needed.

Usage: uv run python scripts/smoke_plugin_launcher.py [--plugin-dir plugin/]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import time
import tomllib

from release import launcher_pin
from smoke_mcpb import PUBLISHED_TOOLS, SmokeFailure, StdioClient

ROOT = Path(__file__).resolve().parents[1]


def launcher_command(plugin_dir: Path, data_dir: Path) -> tuple[list[str], dict[str, str]]:
    """Expand Claude's plugin tokens in command, args, and env without shell parsing or splitting."""
    server = json.loads((plugin_dir / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["dead-letter"]
    command = [server["command"], *server["args"]]
    env = server.get("env", {})
    if (not command or any(not isinstance(value, str) or not value for value in command)
            or not isinstance(env, dict)
            or any(not isinstance(value, str) or not value for item in env.items() for value in item)):
        raise SmokeFailure("plugin launcher command, arguments and env must be nonempty strings")

    def expand(value: str) -> str:
        return value.replace("${CLAUDE_PLUGIN_ROOT}", str(plugin_dir)).replace("${CLAUDE_PLUGIN_DATA}", str(data_dir))

    return [expand(value) for value in command], {key: expand(value) for key, value in env.items()}


def project_environment(env: dict[str, str], data_dir: Path, plugin_version: str) -> Path:
    """The launcher must select the plugin-version-keyed environment under the data directory."""
    expected = data_dir / f"venv-{plugin_version}"
    if env.get("UV_PROJECT_ENVIRONMENT") != str(expected):
        raise SmokeFailure(f"UV_PROJECT_ENVIRONMENT {env.get('UV_PROJECT_ENVIRONMENT')!r} is not {str(expected)!r}")
    return expected


def snapshot(root: Path) -> dict:
    return {
        str(path.relative_to(root)): {
            "mode": path.stat().st_mode,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None,
        }
        for path in [root, *sorted(root.rglob("*"))]
    }


def temporary_environments(cache: Path) -> list[Path]:
    """Leftover temporary environments; without --isolated uv may never create builds-v0."""
    builds = cache / "builds-v0"
    return list(builds.iterdir()) if builds.is_dir() else []


def environment_python_version(venv: Path) -> str:
    config = venv / "pyvenv.cfg"
    if not config.is_file():
        raise SmokeFailure(f"no project environment at {venv}")
    fields = dict(line.split("=", 1) for line in config.read_text(encoding="utf-8").splitlines() if "=" in line)
    fields = {key.strip(): value.strip() for key, value in fields.items()}
    version = fields.get("version_info", "")
    # Recent uv records only the minor version for managed interpreters.
    if not re.fullmatch(r"3\.12(?:\.\d+)*", version):
        raise SmokeFailure(f"launched server environment uses Python {version!r}, expected 3.12")
    return version


def identity(path: Path) -> tuple[int, int, int]:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_mtime_ns


def launch(command: list[str], environment: dict[str, str], cwd: Path, pin: str) -> tuple[float, str, set[str]]:
    """Run one stdio session to a clean exit; return seconds from spawn to tools/list."""
    started = time.monotonic()
    process = subprocess.Popen(
        command, cwd=cwd, env=environment,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=None,
        text=True, encoding="utf-8",
    )
    try:
        client = StdioClient(process)
        initialized = client.request("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "dead-letter-plugin-smoke", "version": "1"},
        })
        version = initialized.get("serverInfo", {}).get("version")
        if version != pin:
            raise SmokeFailure(f"serverInfo version {version!r} does not match plugin pin {pin}")
        client.notify("notifications/initialized")
        tools = {tool["name"] for tool in client.request("tools/list").get("tools", [])}
        elapsed = time.monotonic() - started
        if tools != PUBLISHED_TOOLS:
            raise SmokeFailure(f"tools/list returned {sorted(tools)}, expected {sorted(PUBLISHED_TOOLS)}")
        process.stdin.close()
        try:
            code = process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            raise SmokeFailure("launcher did not exit within 10s after stdin closed") from None
        if code:
            raise SmokeFailure(f"launcher exited with status {code}")
        return elapsed, version, tools
    finally:
        if process.stdin is not None and not process.stdin.closed:
            try:
                process.stdin.close()
            except OSError:
                pass
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)


def check(plugin_dir: Path, cache: Path, data_dir: Path) -> dict:
    project = tomllib.loads((plugin_dir / "pyproject.toml").read_text(encoding="utf-8"))
    pin = launcher_pin(project)
    plugin_version = json.loads((plugin_dir / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))["version"]
    before = snapshot(plugin_dir)
    if (plugin_dir / ".venv").exists():
        raise SmokeFailure("plugin copy already contains a .venv")
    command, launcher_env = launcher_command(plugin_dir, data_dir)
    venv = project_environment(launcher_env, data_dir, plugin_version)
    if venv.exists():
        raise SmokeFailure(f"data directory already contains {venv.name}")
    environment = {**os.environ, "UV_CACHE_DIR": str(cache), "CLAUDE_PLUGIN_ROOT": str(plugin_dir),
                   "CLAUDE_PLUGIN_DATA": str(data_dir), **launcher_env}
    times = []
    for attempt in ("first", "second"):
        elapsed, version, tools = launch(command, environment, plugin_dir.parent, pin)
        times.append(round(elapsed, 3))
        python_version = environment_python_version(venv)
        if attempt == "first":
            built = identity(venv / "pyvenv.cfg")
        elif identity(venv / "pyvenv.cfg") != built:
            raise SmokeFailure("second launch rebuilt the project environment instead of reusing it")
        if snapshot(plugin_dir) != before:
            raise SmokeFailure(f"{attempt} launch changed the read-only plugin copy")
        leftovers = temporary_environments(cache)
        if leftovers:
            raise SmokeFailure(f"{attempt} launch left temporary environments: {[path.name for path in leftovers]}")
    return {"plugin_pin": pin, "plugin_version": plugin_version, "server_version": version,
            "python_version": python_version, "tools": sorted(tools), "exit_code": 0, "plugin_unchanged": True,
            "project_environment": str(venv.relative_to(data_dir)), "environment_reused": True,
            "temporary_environments": [], "first_launch_seconds": times[0], "second_launch_seconds": times[1]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plugin-dir", type=Path, default=ROOT / "plugin")
    args = parser.parse_args(argv)
    try:
        with tempfile.TemporaryDirectory(prefix="dead-letter-plugin-smoke-") as temporary:
            root = Path(temporary)
            plugin = root / "plugin"
            shutil.copytree(args.plugin_dir, plugin)
            cache = root / "cache"
            cache.mkdir()
            # Claude keeps plugin data outside the (possibly read-only) installed plugin copy.
            data = root / "data"
            data.mkdir()
            try:
                for path in [*plugin.rglob("*"), plugin]:
                    path.chmod(path.stat().st_mode & ~0o222)
                result = check(plugin, cache, data)
            finally:
                # Restore only our disposable copy so TemporaryDirectory can remove it.
                for path in [plugin, *plugin.rglob("*")]:
                    path.chmod(path.stat().st_mode | stat.S_IWUSR)
    except (SmokeFailure, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(json.dumps({"schema_version": 1, "status": "failed", "error": str(error)}))
        return 1
    print(json.dumps({"schema_version": 1, "status": "passed", **result}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
