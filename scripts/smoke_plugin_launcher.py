"""Smoke-test the shipped plugin launcher with a read-only copy and empty uv cache.

Speaks initialize / tools/list over stdio, requiring every stdout line to be
JSON-RPC, checks the exact package version, then closes stdin and checks clean
exit with no surviving process under the launcher. The project environment must
be built at the version-keyed path under a separate plugin data directory, and a
second launch must reuse it. A third launch sends SIGTERM to the uv parent and
requires the server under it to exit too. Two sessions then start cold at once
against a fresh cache and data directory and must both pass. Prints a JSON
result. No Claude client, private mail, or app dependencies needed.

Usage: uv run python scripts/smoke_plugin_launcher.py [--plugin-dir plugin/]
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, wait
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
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


def _parse_descendants(root_pid: int, ps_output: str) -> set[int]:
    """Transitive descendants of root_pid in `ps -eo pid=,ppid=` output."""
    children: dict[int, set[int]] = {}
    for line in ps_output.splitlines():
        fields = line.split()
        if len(fields) != 2:
            continue
        try:
            pid, ppid = int(fields[0]), int(fields[1])
        except ValueError:
            continue
        children.setdefault(ppid, set()).add(pid)
    found: set[int] = set()
    pending = [root_pid]
    while pending:
        for child in children.get(pending.pop(), ()):
            if child not in found and child != root_pid:
                found.add(child)
                pending.append(child)
    return found


def _descendant_pids(root_pid: int) -> set[int] | None:
    """Live descendants of root_pid (the server under uv); None where `ps` is unavailable (Windows)."""
    if os.name == "nt":
        return None
    try:
        result = subprocess.run(["ps", "-eo", "pid=,ppid="], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as error:
        raise SmokeFailure(f"cannot list processes with ps: {error}") from None
    if result.returncode:
        raise SmokeFailure(f"ps exited with status {result.returncode}: {result.stderr.strip()[:200]}")
    return _parse_descendants(root_pid, result.stdout)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_pids_gone(pids: set[int], timeout_s: float = 10.0) -> set[int]:
    """Poll until every pid has exited; return the ones still alive at the deadline."""
    if os.name == "nt":
        return set()
    deadline = time.monotonic() + timeout_s
    alive = {pid for pid in pids if _alive(pid)}
    while alive and time.monotonic() < deadline:
        time.sleep(0.05)
        alive = {pid for pid in alive if _alive(pid)}
    return alive


def _kill_pids(pids: set[int]) -> None:
    """Best-effort cleanup so a failed check does not leave servers behind."""
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _check_no_orphans(descendants: set[int] | None, timeout_s: float, context: str) -> None:
    survivors = _wait_pids_gone(descendants or set(), timeout_s)
    if survivors:
        _kill_pids(survivors)
        raise SmokeFailure(f"{context}: descendant processes {sorted(survivors)} still alive after {timeout_s:g}s")


def _close_stdin(process: subprocess.Popen) -> None:
    if process.stdin is not None and not process.stdin.closed:
        try:
            process.stdin.close()
        except OSError:
            pass


def _cleanup(process: subprocess.Popen, descendants: set[int] | None) -> None:
    _close_stdin(process)
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
    if descendants:
        _kill_pids({pid for pid in descendants if _alive(pid)})


def terminate_tree(process: subprocess.Popen, descendants: set[int] | None, timeout_s: float = 10.0) -> None:
    """SIGTERM the launcher parent, close stdin, and require it and every descendant to exit."""
    process.terminate()
    _close_stdin(process)
    try:
        process.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        raise SmokeFailure(f"launcher did not exit within {timeout_s:g}s after SIGTERM") from None
    _check_no_orphans(descendants, timeout_s, "after SIGTERM to the launcher")


def launch(command: list[str], environment: dict[str, str], cwd: Path, pin: str, *,
           timeout_s: float = 10.0, sigterm: bool = False,
           barrier: threading.Barrier | None = None) -> dict:
    """Run one stdio session and tear it down by closing stdin, or by SIGTERM to the parent.

    Every stdout line must be JSON-RPC. Returns seconds from spawn to tools/list,
    the server version and tools, and how many descendants of the launcher were
    live (None where process trees cannot be listed).
    """
    if barrier is not None:
        barrier.wait(timeout=60)
    started = time.monotonic()
    process = subprocess.Popen(
        command, cwd=cwd, env=environment,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=None,
        text=True, encoding="utf-8",
    )
    descendants: set[int] | None = None
    try:
        client = StdioClient(process, strict_stdout=True)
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
        descendants = _descendant_pids(process.pid)
        if sigterm:
            if descendants is not None and not descendants:
                raise SmokeFailure("observed no process under the launcher; cannot check SIGTERM teardown")
            terminate_tree(process, descendants, timeout_s)
        else:
            _close_stdin(process)
            try:
                code = process.wait(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                raise SmokeFailure(f"launcher did not exit within {timeout_s:g}s after stdin closed") from None
            if code:
                raise SmokeFailure(f"launcher exited with status {code}")
            _check_no_orphans(descendants, timeout_s, "after stdin closed")
        return {"seconds": elapsed, "version": version, "tools": tools,
                "descendants": None if descendants is None else len(descendants)}
    finally:
        _cleanup(process, descendants)


def concurrent_launches(command: list[str], environment: dict[str, str], cwd: Path, pin: str, *,
                        timeout_s: float = 10.0, sessions: int = 2) -> list[dict]:
    """Start sessions at the same instant; every one must pass, and the first failure is raised."""
    barrier = threading.Barrier(sessions)
    with ThreadPoolExecutor(max_workers=sessions) as pool:
        futures = [pool.submit(launch, command, environment, cwd, pin, timeout_s=timeout_s, barrier=barrier)
                   for _ in range(sessions)]
        wait(futures)
    errors = [future.exception() for future in futures if future.exception() is not None]
    if errors:
        raise errors[0]
    return [future.result() for future in futures]


def uv_version(executable: str) -> str:
    result = subprocess.run([executable, "--version"], capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise SmokeFailure(f"{executable} --version exited with status {result.returncode}")
    return result.stdout.strip()


def check(plugin_dir: Path, cache: Path, data_dir: Path, concurrent_cache: Path, concurrent_data: Path,
          timeout_s: float = 10.0) -> dict:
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
    observed_uv = uv_version(command[0])
    environment = {**os.environ, "UV_CACHE_DIR": str(cache), "CLAUDE_PLUGIN_ROOT": str(plugin_dir),
                   "CLAUDE_PLUGIN_DATA": str(data_dir), **launcher_env}

    def verify(attempt: str, environment_cache: Path) -> None:
        if snapshot(plugin_dir) != before:
            raise SmokeFailure(f"{attempt} launch changed the read-only plugin copy")
        leftovers = temporary_environments(environment_cache)
        if leftovers:
            raise SmokeFailure(f"{attempt} launch left temporary environments: {[path.name for path in leftovers]}")

    times = []
    descendants: dict[str, object] = {}
    for attempt in ("first", "second", "sigterm"):
        result = launch(command, environment, plugin_dir.parent, pin, timeout_s=timeout_s,
                        sigterm=attempt == "sigterm")
        version, tools = result["version"], result["tools"]
        descendants[attempt] = result["descendants"]
        if attempt != "sigterm":
            times.append(round(result["seconds"], 3))
        python_version = environment_python_version(venv)
        if attempt == "first":
            built = identity(venv / "pyvenv.cfg")
        elif identity(venv / "pyvenv.cfg") != built:
            raise SmokeFailure(f"{attempt} launch rebuilt the project environment instead of reusing it")
        verify(attempt, cache)

    # Two sessions starting cold at once race to build the same project environment.
    concurrent_command, concurrent_env = launcher_command(plugin_dir, concurrent_data)
    concurrent_venv = project_environment(concurrent_env, concurrent_data, plugin_version)
    if concurrent_venv.exists():
        raise SmokeFailure(f"concurrent data directory already contains {concurrent_venv.name}")
    results = concurrent_launches(
        concurrent_command,
        {**os.environ, "UV_CACHE_DIR": str(concurrent_cache), "CLAUDE_PLUGIN_ROOT": str(plugin_dir),
         "CLAUDE_PLUGIN_DATA": str(concurrent_data), **concurrent_env},
        plugin_dir.parent, pin, timeout_s=timeout_s)
    environment_python_version(concurrent_venv)
    verify("concurrent", concurrent_cache)
    descendants["concurrent"] = [result["descendants"] for result in results]
    return {"plugin_pin": pin, "plugin_version": plugin_version, "server_version": version,
            "python_version": python_version, "tools": sorted(tools), "exit_code": 0, "plugin_unchanged": True,
            "project_environment": str(venv.relative_to(data_dir)), "environment_reused": True,
            "temporary_environments": [], "first_launch_seconds": times[0], "second_launch_seconds": times[1],
            "uv_version": observed_uv, "strict_stdout": True, "descendant_pids": descendants,
            "sigterm_teardown": "passed", "concurrent_dual_launch": "passed",
            "concurrent_launch_seconds": [round(result["seconds"], 3) for result in results]}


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
            # The concurrent check starts from its own empty cache and data directory.
            concurrent_cache = root / "concurrent-cache"
            concurrent_cache.mkdir()
            concurrent_data = root / "concurrent-data"
            concurrent_data.mkdir()
            try:
                for path in [*plugin.rglob("*"), plugin]:
                    path.chmod(path.stat().st_mode & ~0o222)
                result = check(plugin, cache, data, concurrent_cache, concurrent_data)
            finally:
                # Restore only our disposable copy so TemporaryDirectory can remove it.
                for path in [plugin, *plugin.rglob("*")]:
                    path.chmod(path.stat().st_mode | stat.S_IWUSR)
    except (SmokeFailure, RuntimeError, OSError, ValueError, KeyError, TypeError,
            subprocess.SubprocessError) as error:
        print(json.dumps({"schema_version": 1, "status": "failed", "error": str(error)}))
        return 1
    print(json.dumps({"schema_version": 1, "status": "passed", **result}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
