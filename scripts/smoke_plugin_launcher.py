"""Smoke-test the shipped plugin launcher with a read-only copy and empty uv cache.

Speaks initialize / tools/list over stdio, requiring every stdout line through
EOF to be a JSON-RPC 2.0 message, checks the exact package version and that MCP
skills are off (the plugin ships its own skill), verifies the active isolated
Python 3.12 environment, then closes stdin and checks clean exit with no
surviving process under the launcher and no leftover temporary environment in
uv's cache. Each launch runs in its own process group on POSIX, so leftovers are
found and, on failure, killed by group. A second launch verifies cached
startup, two sessions then start cold at once against a fresh cache (unless
DEAD_LETTER_SMOKE_UV_CACHE_DIR is set to reuse downloaded wheels between CI
runs without inflating public PyPI download counts) and must both pass, and a
final launch sends SIGTERM to the uv parent, keeping stdin open, requiring the
server under it to exit too (skipped on Windows). Prints a JSON result. No
Claude client, private mail, or app dependencies needed.

Usage: uv run python scripts/smoke_plugin_launcher.py [--plugin-dir plugin/]
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, wait
import hashlib
import json
import os
from pathlib import Path, PurePath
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
SKILLS_EXTENSION = "io.modelcontextprotocol/skills"


def launcher_command(plugin_dir: Path, data_dir: PurePath) -> tuple[list[str], dict[str, str]]:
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


def reject_reserved_launcher_env(env: Mapping[str, str]) -> None:
    """Claude Desktop's PluginMcpHostConfig rejects reserved runtime env vars like UV_PROJECT_ENVIRONMENT."""
    if "UV_PROJECT_ENVIRONMENT" in env:
        raise SmokeFailure("plugin launcher must not set reserved env var UV_PROJECT_ENVIRONMENT")


def snapshot(root: Path) -> dict:
    return {
        str(path.relative_to(root)): {
            "mode": path.stat().st_mode,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None,
        }
        for path in [root, *sorted(root.rglob("*"))]
    }


def temporary_environments(cache: Path) -> list[Path]:
    """Temporary environments currently present under uv's builds-v0 directory."""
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


def running_python_version(cache: Path) -> str:
    """Inspect the sole active isolated environment while a single launched server is running."""
    envs = [path for path in temporary_environments(cache) if (path / "pyvenv.cfg").is_file()]
    if len(envs) != 1:
        raise SmokeFailure(f"expected one active isolated uv environment, found {len(envs)}")
    return environment_python_version(envs[0])


# How long a failed check's cleanup waits after SIGTERM to the process group before SIGKILL.
KILL_GRACE_SECONDS = 2.0


def _parse_process_tree(
    root_pid: int,
    ps_output: str,
    tracked: Mapping[int, str] | None = None,
    *,
    include_root_group: bool = True,
    root_reaped: bool = False,
    root_reused: list[bool] | None = None,
) -> dict[int, str]:
    """Live processes under root_pid in `ps -eo pid=,ppid=,pgid=,stat=,lstart=` output.

    Returns ``{pid: lstart}`` mapping each live descendant to its start
    timestamp identity. When ``include_root_group`` is true (and ``root_pid``
    has not been reused after being reaped), a process counts if it is in
    root_pid's process group (which survives reparenting to init once the
    launcher exits), matches an already-observed descendant in ``tracked`` by
    both PID and start identity (preventing PID-reuse false matches), or is a
    transitive child of root_pid or any of those members. When
    ``include_root_group`` is false or ``root_reaped`` is true while ``root_pid``
    reappears in ``ps``, only verified ``tracked`` identities and their
    transitive children count (and ``root_reused`` is flagged so callers latch
    ``include_root_group=False`` across subsequent polls). Zombies have already
    exited and do not count; neither does root_pid.
    """
    children: dict[int, set[int]] = {}
    rows: dict[int, tuple[int, str, str]] = {}
    for line in ps_output.splitlines():
        fields = line.split(None, 4)
        if len(fields) != 5:
            continue
        try:
            pid, ppid, pgid = int(fields[0]), int(fields[1]), int(fields[2])
        except ValueError:
            continue
        ident = fields[4].strip()
        if not ident:
            continue
        rows[pid] = (pgid, fields[3], ident)
        children.setdefault(ppid, set()).add(pid)
    reused = root_reaped and root_pid in rows
    if reused and root_reused is not None:
        root_reused.append(True)
    tracked_map = tracked or {}
    members = {pid for pid, ident in tracked_map.items() if pid in rows and rows[pid][2] == ident}
    if include_root_group and not reused:
        members |= {pid for pid, (pgid, _, _) in rows.items() if pgid == root_pid} | {root_pid}
    pending = list(members)
    while pending:
        for child in children.get(pending.pop(), ()):
            if child not in members:
                members.add(child)
                pending.append(child)
    members.discard(root_pid)
    return {pid: rows[pid][2] for pid in members if not rows[pid][1].startswith("Z")}


def _list_tree(
    root_pid: int,
    tracked: Mapping[int, str] | None = None,
    *,
    include_root_group: bool = True,
    root_reaped: bool = False,
    root_reused: list[bool] | None = None,
) -> dict[int, str] | None:
    """Live processes under the launcher root_pid as ``{pid: identity}``; None on Windows."""
    if os.name == "nt":
        return None
    try:
        result = subprocess.run(["ps", "-eo", "pid=,ppid=,pgid=,stat=,lstart="], capture_output=True, text=True,
                                timeout=10)
    except (OSError, subprocess.SubprocessError) as error:
        raise SmokeFailure(f"cannot list processes with ps: {error}") from None
    if result.returncode:
        raise SmokeFailure(f"ps exited with status {result.returncode}: {result.stderr.strip()[:200]}")
    return _parse_process_tree(
        root_pid,
        result.stdout,
        tracked,
        include_root_group=include_root_group,
        root_reaped=root_reaped,
        root_reused=root_reused,
    )


def _wait_tree_gone(
    root_pid: int,
    timeout_s: float = 10.0,
    tracked: dict[int, str] | None = None,
    *,
    root_reaped: bool = False,
) -> dict[int, str]:
    """Poll the live tree under root_pid until it is empty; return what is still alive at the deadline.

    Observed ``{pid: identity}`` entries in ``tracked`` are updated to the live
    survivors on each poll so out-of-group descendants stay verified across
    reparenting without retaining exited PIDs. If ``root_pid`` is ever observed
    reused after being reaped, group-ID matching is permanently disabled for
    all remaining polls.
    """
    deadline = time.monotonic() + timeout_s
    active = dict(tracked) if tracked else {}
    include_root_group = True
    while True:
        reused: list[bool] = []
        if active or root_reaped or not include_root_group:
            survivors = (
                _list_tree(
                    root_pid,
                    active or None,
                    include_root_group=include_root_group,
                    root_reaped=root_reaped,
                    root_reused=reused,
                )
                or {}
            )
        else:
            survivors = _list_tree(root_pid) or {}
        if reused:
            include_root_group = False
        active = dict(survivors)
        if tracked is not None:
            tracked.clear()
            tracked.update(survivors)
        if not survivors or time.monotonic() >= deadline:
            return survivors
        time.sleep(0.05)


def _check_no_orphans(root_pid: int, timeout_s: float, context: str, budget_s: float | None = None,
                      tracked: dict[int, str] | None = None, *, root_reaped: bool = False) -> None:
    survivors = _wait_tree_gone(root_pid, timeout_s, tracked=tracked, root_reaped=root_reaped)
    if survivors:
        raise SmokeFailure(f"{context}: processes {sorted(survivors)} under the launcher still alive "
                           f"after {timeout_s if budget_s is None else budget_s:g}s")


def _spawn(command: list[str], cwd: Path, environment: dict[str, str]) -> subprocess.Popen:
    """Start the launcher; on POSIX as a new session, so its pid is the process group id of everything under it."""
    return subprocess.Popen(
        command, cwd=cwd, env=environment,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=None,
        text=True, encoding="utf-8", start_new_session=os.name != "nt",
    )


def _close_stdin(process: subprocess.Popen) -> None:
    if process.stdin is not None and not process.stdin.closed:
        try:
            process.stdin.close()
        except OSError:
            pass


def _kill_group(process: subprocess.Popen) -> None:
    """After a failure, SIGTERM then SIGKILL the launcher's process group while the leader is unreaped.

    Once ``process`` has been reaped (``process.returncode is not None``), its
    PID and PGID are no longer pinned by the kernel and may belong to an
    unrelated process, so this function sends no signal; callers clean up any
    verified post-reap survivors via ``_kill_tracked``.
    """
    if process.returncode is not None:
        return
    if os.name == "nt":
        if process.poll() is None:
            process.kill()
        return
    # Keep the leader unreaped between SIGTERM and SIGKILL so the kernel pins
    # process.pid / PGID against reuse throughout cleanup; _cleanup reaps it in finally.
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except (ProcessLookupError, OSError):
        return
    deadline = time.monotonic() + KILL_GRACE_SECONDS
    while time.monotonic() < deadline:
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            return
        except OSError:
            break
        time.sleep(0.05)
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, OSError):
        return


def _kill_tracked(tracked: Mapping[int, str], root_pid: int) -> None:
    """After a failure, SIGTERM then SIGKILL verified surviving descendants and any children they spawn."""
    if os.name == "nt":
        return
    targets = {pid: ident for pid, ident in tracked.items() if pid not in (root_pid, os.getpid())}
    if not targets:
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        signaled: set[tuple[int, str]] = set()
        deadline = time.monotonic() + KILL_GRACE_SECONDS
        while True:
            live = _list_tree(root_pid, targets, include_root_group=False) or {}
            targets = {pid: ident for pid, ident in live.items() if pid not in (root_pid, os.getpid())}
            if not targets:
                return
            for pid, ident in sorted(targets.items()):
                if (pid, ident) not in signaled:
                    try:
                        os.kill(pid, sig)
                    except (ProcessLookupError, PermissionError):
                        pass
                    signaled.add((pid, ident))
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
    live = _list_tree(root_pid, targets, include_root_group=False) or {}
    survivors = {pid: ident for pid, ident in live.items() if pid not in (root_pid, os.getpid())}
    if survivors:
        raise SmokeFailure(f"cleanup could not stop surviving processes {sorted(survivors)} under the launcher")


def _cleanup(process: subprocess.Popen, clean_exit: bool, tracked: Mapping[int, str] | None = None) -> None:
    """Close stdin and reap the launcher; after a failure, first kill its unreaped group and tracked survivors.

    A clean exit sends no signal: the launcher is reaped and nothing under it is
    left, so its pid and group id may already belong to unrelated processes.
    Once the launcher is already reaped, ``_kill_group`` is skipped so a reused
    PGID is never signaled; only verified ``tracked`` identities are signaled.
    """
    try:
        if not clean_exit:
            if process.returncode is None:
                _kill_group(process)
            if tracked:
                _kill_tracked(tracked, process.pid)
    finally:
        _close_stdin(process)
        if process.poll() is None:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)


def _wait_exit_pinned(process: subprocess.Popen, timeout_s: float) -> tuple[bool, bool]:
    """Wait for ``process`` to exit; return ``(exited, pinned)``.

    ``pinned`` is True only when POSIX ``os.waitid(..., WEXITED | WNOWAIT)``
    confirmed the exit without reaping, guaranteeing the kernel still pins
    ``process.pid`` and its PGID against reuse. An already-reaped process
    (e.g., reaped by ``process.terminate()`` polling) or fallback ``wait()``
    returns ``(True, False)`` so callers never admit new members by root PID/PGID.
    """
    if process.returncode is not None:
        return True, False
    if os.name == "nt" or not (hasattr(os, "waitid") and hasattr(os, "WNOWAIT")):
        try:
            process.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            return False, False
        return True, False
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            info = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
        except ChildProcessError:
            return True, False
        if info is not None:
            return True, True
        if time.monotonic() >= deadline:
            return False, False
        time.sleep(0.02)


def terminate_tree(process: subprocess.Popen, timeout_s: float = 10.0,
                   tracked: dict[int, str] | None = None) -> None:
    """SIGTERM the launcher parent and require it and everything under it to exit.

    Stdin stays open, so a server the parent abandons cannot pass by exiting on
    EOF; _cleanup closes it afterwards.
    """
    deadline = time.monotonic() + timeout_s
    process.terminate()
    exited, pinned = _wait_exit_pinned(process, timeout_s)
    if not exited:
        raise SmokeFailure(f"launcher did not exit within {timeout_s:g}s after SIGTERM")
    # Capture shutdown-spawned descendants only when WNOWAIT confirmed the launcher PID is still pinned.
    if pinned and tracked is not None:
        captured = _list_tree(process.pid, tracked) or {}
        tracked.update(captured)
    try:
        process.wait(timeout=max(0.1, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        raise SmokeFailure(f"launcher did not exit within {timeout_s:g}s after SIGTERM") from None
    _check_no_orphans(process.pid, max(0.0, deadline - time.monotonic()), "after SIGTERM to the launcher",
                      budget_s=timeout_s, tracked=tracked, root_reaped=True)


def launch(command: list[str], environment: dict[str, str], cwd: Path, pin: str, *,
           timeout_s: float = 10.0, sigterm: bool = False,
           barrier: threading.Barrier | None = None,
           on_ready: Callable[[], None] | None = None) -> dict:
    """Run one stdio session and tear it down by closing stdin, or by SIGTERM to the parent.

    Every stdout line through EOF must be newline-terminated JSON-RPC 2.0.
    Returns seconds from spawn to tools/list, the server version and tools, and
    how many processes were live under the launcher (None where process trees
    cannot be listed).
    """
    if barrier is not None:
        barrier.wait(timeout=60)
    started = time.monotonic()
    process = _spawn(command, cwd, environment)
    clean_exit = False
    tracked: dict[int, str] = {}
    primary_error: Exception | None = None
    try:
        client = StdioClient(process, strict_stdout=True)
        initialized = client.request("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "dead-letter-plugin-smoke", "version": "1"},
        })
        version = initialized.get("serverInfo", {}).get("version")
        if version != pin:
            raise SmokeFailure(f"serverInfo version {version!r} does not match plugin pin {pin}")
        # The plugin has its own gated skill, so its server must never offer the portable one.
        if SKILLS_EXTENSION in ((initialized.get("capabilities") or {}).get("extensions") or {}):
            raise SmokeFailure(f"plugin launcher advertises {SKILLS_EXTENSION}; it must keep MCP skills off")
        client.notify("notifications/initialized")
        tools = {tool["name"] for tool in client.request("tools/list").get("tools", [])}
        elapsed = time.monotonic() - started
        if tools != PUBLISHED_TOOLS:
            raise SmokeFailure(f"tools/list returned {sorted(tools)}, expected {sorted(PUBLISHED_TOOLS)}")
        if on_ready is not None:
            on_ready()
        descendants = _list_tree(process.pid)
        if descendants:
            tracked.update(descendants)
        if sigterm:
            if descendants is not None and not descendants:
                raise SmokeFailure("observed no process under the launcher; cannot check SIGTERM teardown")
            terminate_tree(process, timeout_s, tracked=tracked)
        else:
            _close_stdin(process)
            wait_deadline = time.monotonic() + timeout_s
            exited, pinned = _wait_exit_pinned(process, timeout_s)
            if not exited:
                raise SmokeFailure(f"launcher did not exit within {timeout_s:g}s after stdin closed")
            # Capture shutdown-spawned descendants only when WNOWAIT confirmed the launcher PID is still pinned.
            if pinned:
                captured = _list_tree(process.pid, tracked) or {}
                tracked.update(captured)
            try:
                code = process.wait(timeout=max(0.1, wait_deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                raise SmokeFailure(f"launcher did not exit within {timeout_s:g}s after stdin closed") from None
            if code:
                if not pinned:
                    # Guarded post-reap scan for POSIX platforms without waitid/WNOWAIT:
                    # captures shutdown helpers while refusing a reused launcher PID.
                    try:
                        tracked.update(_list_tree(process.pid, tracked, root_reaped=True) or {})
                    except SmokeFailure as scan_error:
                        raise SmokeFailure(
                            f"launcher exited with status {code}; post-reap scan also failed: {scan_error}"
                        ) from scan_error
                raise SmokeFailure(f"launcher exited with status {code}")
            _check_no_orphans(process.pid, timeout_s, "after stdin closed", tracked=tracked, root_reaped=True)
        # Process teardown succeeded (parent reaped, no tracked descendants alive):
        # never signal the old PGID during cleanup even if trailing stdout fails below.
        clean_exit = True
        # Shutdown output counts too: everything up to EOF must be JSON-RPC 2.0.
        client.drain_strict(timeout=timeout_s)
        return {"seconds": elapsed, "version": version, "tools": tools,
                "descendants": None if descendants is None else len(descendants)}
    except Exception as error:
        primary_error = error
        raise
    finally:
        try:
            _cleanup(process, clean_exit, tracked=tracked)
        except Exception as cleanup_error:
            if primary_error is None:
                raise
            raise SmokeFailure(f"{primary_error}; cleanup also failed: {cleanup_error}") from primary_error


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
    reject_reserved_launcher_env(launcher_env)
    observed_uv = uv_version(command[0])
    environment = {**os.environ, "UV_CACHE_DIR": str(cache), "CLAUDE_PLUGIN_ROOT": str(plugin_dir),
                   "CLAUDE_PLUGIN_DATA": str(data_dir), **launcher_env}

    def verify(attempt: str, environment_cache: Path, target_data: Path, *, check_builds: bool = True) -> None:
        if snapshot(plugin_dir) != before:
            raise SmokeFailure(f"{attempt} launch changed the read-only plugin copy")
        if target_data.exists() and any(target_data.iterdir()):
            raise SmokeFailure(f"{attempt} launch wrote unexpected files into plugin data directory")
        if check_builds:
            leftovers = temporary_environments(environment_cache)
            if leftovers:
                raise SmokeFailure(f"{attempt} launch left temporary environments: {[path.name for path in leftovers]}")

    times = []
    descendants: dict[str, object] = {}
    observed_python: list[str] = []
    version = ""
    tools: set[str] = set()
    for attempt in ("first", "second"):
        result = launch(
            command, environment, plugin_dir.parent, pin, timeout_s=timeout_s,
            on_ready=lambda: observed_python.append(running_python_version(cache)),
        )
        version, tools = result["version"], result["tools"]
        descendants[attempt] = result["descendants"]
        times.append(round(result["seconds"], 3))
        verify(attempt, cache, data_dir)
    python_version = observed_python[-1]

    # Two sessions starting cold at once each isolate cleanly without racing on a shared venv.
    concurrent_command, concurrent_env = launcher_command(plugin_dir, concurrent_data)
    reject_reserved_launcher_env(concurrent_env)
    results = concurrent_launches(
        concurrent_command,
        {**os.environ, "UV_CACHE_DIR": str(concurrent_cache), "CLAUDE_PLUGIN_ROOT": str(plugin_dir),
         "CLAUDE_PLUGIN_DATA": str(concurrent_data), **concurrent_env},
        plugin_dir.parent, pin, timeout_s=timeout_s)
    verify("concurrent", concurrent_cache, concurrent_data)
    descendants["concurrent"] = [result["descendants"] for result in results]

    # Windows has no POSIX SIGTERM and no process groups to inspect, so it skips that attempt.
    sigterm_supported = os.name != "nt"
    if sigterm_supported:
        sigterm_result = launch(command, environment, plugin_dir.parent, pin, timeout_s=timeout_s, sigterm=True)
        descendants["sigterm"] = sigterm_result["descendants"]
        verify("sigterm", cache, data_dir, check_builds=False)
    teardown = {"sigterm_teardown": "passed"} if sigterm_supported else {
        "sigterm_teardown": "skipped", "sigterm_teardown_reason": "POSIX SIGTERM check is not applicable on Windows"}
    return {"plugin_pin": pin, "plugin_version": plugin_version, "server_version": version,
            "python_version": python_version, "tools": sorted(tools), "exit_code": 0, "plugin_unchanged": True,
            "isolated": True, "temporary_environments": [],
            "first_launch_seconds": times[0], "second_launch_seconds": times[1],
            "uv_version": observed_uv, "strict_stdout": True, "descendant_pids": descendants,
            **teardown, "concurrent_dual_launch": "passed",
            "concurrent_launch_seconds": [round(result["seconds"], 3) for result in results]}


def resolve_cache_dirs(root: Path, env: Mapping[str, str] | None = None) -> tuple[Path, Path]:
    """Return (cache, concurrent_cache); reuse DEAD_LETTER_SMOKE_UV_CACHE_DIR when set."""
    source = os.environ if env is None else env
    shared = source.get("DEAD_LETTER_SMOKE_UV_CACHE_DIR", "").strip()
    if shared:
        cache = Path(shared)
        cache.mkdir(parents=True, exist_ok=True)
        return cache, cache
    cache = root / "cache"
    cache.mkdir()
    # Without a shared wheel cache, the concurrent check starts from its own empty cache.
    concurrent_cache = root / "concurrent-cache"
    concurrent_cache.mkdir()
    return cache, concurrent_cache


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plugin-dir", type=Path, default=ROOT / "plugin")
    args = parser.parse_args(argv)
    try:
        with tempfile.TemporaryDirectory(prefix="dead-letter-plugin-smoke-") as temporary:
            root = Path(temporary)
            plugin = root / "plugin"
            shutil.copytree(args.plugin_dir, plugin)
            cache, concurrent_cache = resolve_cache_dirs(root)
            # Claude keeps plugin data outside the (possibly read-only) installed plugin copy.
            data = root / "data"
            data.mkdir()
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
