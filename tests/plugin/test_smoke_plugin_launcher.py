"""Offline launcher expansion contracts; the CI smoke tests the actual runtime."""
from __future__ import annotations

from collections.abc import Mapping
import functools
import importlib.util
import json
import os
from pathlib import Path, PureWindowsPath
import signal
import subprocess
import sys
import textwrap
import time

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


def test_shipped_manifest_project_environment_accepts_windows_path_semantics():
    plugin_dir = ROOT / "plugin"
    plugin_version = json.loads((plugin_dir / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))["version"]
    win_data = PureWindowsPath(r"C:\plugin-data")
    _command, env = smoke.launcher_command(plugin_dir, win_data)
    assert env["UV_PROJECT_ENVIRONMENT"] == rf"C:\plugin-data/venv-{plugin_version}"
    assert smoke.project_environment(env, win_data, plugin_version) == win_data / f"venv-{plugin_version}"
    with pytest.raises(smoke.SmokeFailure, match="UV_PROJECT_ENVIRONMENT"):
        smoke.project_environment(
            {"UV_PROJECT_ENVIRONMENT": r"C:\plugin-data/venv-0.0.0"}, win_data, plugin_version
        )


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


POSIX_ONLY = pytest.mark.skipif(os.name == "nt", reason="process-tree checks use ps and POSIX signals")
PIN = "9.9.9"

# A stand-in for `uv run ... dead-letter-mcp`: "parent" spawns a "server" child
# that inherits its stdio, the way uv supervises the real server. Every pid the
# fake starts is appended to pid_dir/<parent pid> as ground truth for tests.
FAKE_LAUNCHER = textwrap.dedent("""
    import argparse, json, os, signal, subprocess, sys, time

    TOOLS = %s

    def record(path, pid):
        # One whole line per write, so a concurrent reader never sees half a pid.
        with open(path, "a") as handle:
            handle.write(f"{pid}\\n")

    def parent(policy, pid_dir, rest):
        record_path = os.path.join(pid_dir, str(os.getpid()))
        children = []

        def on_term(signum, frame):
            # Forward like uv does; the main thread's wait() then returns.
            # Calling child.wait() here would deadlock on Popen's wait lock.
            if policy == "forward":
                for child in children:
                    child.terminate()
            else:
                os._exit(0)

        # Installed before the server exists, and the smoke sends SIGTERM only
        # after the server has answered, so SIGTERM cannot beat the handler.
        signal.signal(signal.SIGTERM, on_term)
        child = subprocess.Popen([sys.executable, __file__, *rest, "--record", record_path])
        children.append(child)
        record(record_path, child.pid)
        sys.exit(child.wait())

    def server(argv):
        parser = argparse.ArgumentParser()
        parser.add_argument("version")
        parser.add_argument("--junk-once")
        parser.add_argument("--rendezvous")
        parser.add_argument("--linger", action="store_true")
        parser.add_argument("--ignore-term", action="store_true")
        parser.add_argument("--after-tools", help="stdout line written right after the tools/list reply")
        parser.add_argument("--at-eof", help="stdout line written once stdin closes")
        parser.add_argument("--spawn-on-eof", action="store_true")
        parser.add_argument("--detach-group", action="store_true")
        parser.add_argument("--close-stdout-after-tools", action="store_true")
        parser.add_argument("--detached-helper", action="store_true")
        parser.add_argument("--capabilities", type=json.loads)
        parser.add_argument("--record")
        args = parser.parse_args(argv)
        if args.detach_group and hasattr(os, "setpgid"):
            os.setpgid(0, 0)
        if args.detached_helper:
            helper = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                start_new_session=os.name != "nt",
            )
            record(args.record, helper.pid)
        if args.ignore_term:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        for line in sys.stdin:
            message = json.loads(line)
            if "id" not in message:
                continue
            if message["method"] == "initialize":
                if args.rendezvous:
                    open(os.path.join(args.rendezvous, str(os.getpid())), "w").close()
                    deadline = time.monotonic() + 10
                    while len(os.listdir(args.rendezvous)) < 2:
                        if time.monotonic() > deadline:
                            sys.exit(3)
                        time.sleep(0.02)
                if args.junk_once:
                    try:
                        os.close(os.open(args.junk_once, os.O_CREAT | os.O_EXCL))
                        print("stray log line on stdout", flush=True)
                    except FileExistsError:
                        pass
                result = {"serverInfo": {"name": "fake", "version": args.version}}
                if args.capabilities is not None:
                    result["capabilities"] = args.capabilities
            else:
                result = {"tools": [{"name": name} for name in TOOLS]}
            print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
            if message["method"] == "tools/list":
                if args.after_tools:
                    print(args.after_tools, flush=True)
                if args.close_stdout_after_tools:
                    sys.stdout.flush()
                    sys.stdout.close()
                    os.close(1)
        if args.at_eof:
            print(args.at_eof, flush=True)
        if args.spawn_on_eof:
            # Started during shutdown, in the launcher's process group, after any snapshot.
            helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
            record(args.record, helper.pid)
        if args.linger:
            time.sleep(60)

    if sys.argv[1] == "parent":
        parent(sys.argv[2], sys.argv[3], sys.argv[4:])
    else:
        server(sys.argv[2:])
""") % sorted(smoke.PUBLISHED_TOOLS)


@pytest.fixture
def pid_dir(tmp_path):
    path = tmp_path / "pids"
    path.mkdir()
    return path


@pytest.fixture
def fake_launcher(tmp_path, pid_dir):
    script = tmp_path / "fake_launcher.py"
    script.write_text(FAKE_LAUNCHER)

    def command(*server_args: str, policy: str = "forward") -> list[str]:
        return [sys.executable, str(script), "parent", policy, str(pid_dir), "server", *server_args]

    return command


def _recorded_pids(pid_dir: Path, root_pid: int | None = None) -> set[int]:
    """Every pid the fake launcher(s) recorded; complete lines only."""
    records = [pid_dir / str(root_pid)] if root_pid is not None else list(pid_dir.iterdir())
    pids = set()
    for record in records:
        if record.exists():
            pids |= {int(line) for line in record.read_text().splitlines(keepends=True) if line.endswith("\n")}
    return pids


_OS_KILL = os.kill


@functools.lru_cache(maxsize=1)
def _ps_blocked() -> bool:
    try:
        subprocess.run(["ps", "-p", str(os.getpid())], capture_output=True, timeout=10)
    except PermissionError:
        return True
    return False


def _pid_is_live(pid: int) -> bool:
    """True when pid exists and is not an exited zombie (Linux containers may not reap orphans)."""
    if Path("/proc").is_dir():
        try:
            text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return False
        except OSError:
            pass
        else:
            after_comm = text.rsplit(")", 1)
            if len(after_comm) == 2:
                fields = after_comm[1].split()
                return bool(fields) and fields[0] not in {"Z", "X", "x"}
    try:
        _OS_KILL(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    if not _ps_blocked():
        result = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=10)
        state = result.stdout.strip()
        if result.returncode != 0 or not state:
            try:
                _OS_KILL(pid, 0)
            except ProcessLookupError:
                return False
            except PermissionError:
                pass
            raise RuntimeError(
                f"ps failed to inspect live pid {pid} (rc={result.returncode}): {result.stderr.strip()[:200]}"
            )
        return not state.startswith("Z")
    return True


def _recorded_tree(
    pid_dir: Path,
    root_pid: int,
    tracked: Mapping[int, str] | None = None,
    *,
    include_root_group: bool = True,
    root_reaped: bool = False,
    root_reused: list[bool] | None = None,
) -> dict[int, str] | None:
    """Live non-zombie members of root_pid's tree or process group among recorded pids as ``{pid: identity}``."""
    if os.name == "nt":
        return None
    deadline = time.monotonic() + 5
    while not _recorded_pids(pid_dir, root_pid):
        assert time.monotonic() < deadline, f"fake launcher {root_pid} recorded no child"
        time.sleep(0.01)
    root_live = not root_reaped and _pid_is_live(root_pid)
    tracked_map = tracked or {}
    live: dict[int, str] = {}
    for pid in _recorded_pids(pid_dir, root_pid):
        if not _pid_is_live(pid):
            continue
        try:
            in_group = include_root_group and os.getpgid(pid) == root_pid
        except (ProcessLookupError, PermissionError):
            continue
        ident = f"recorded-{pid}"
        if in_group or tracked_map.get(pid) == ident or root_live:
            live[pid] = ident
    return live


def _all_gone(pids: set[int] | Mapping[int, str], timeout_s: float = 5.0) -> bool:
    """True once none of pids is a live non-zombie process."""
    deadline = time.monotonic() + timeout_s
    while True:
        alive = {pid for pid in pids if _pid_is_live(pid)}
        if not alive or time.monotonic() >= deadline:
            return not alive
        time.sleep(0.05)


@pytest.fixture
def process_tree(monkeypatch, pid_dir):
    """Real processes and process groups, but the process table comes from the fake launcher's record.

    Some sandboxes (macOS Seatbelt) refuse to exec the setuid `ps`; the real
    `ps` path is covered by test_list_tree_sees_a_real_grandchild.
    """
    monkeypatch.setattr(
        smoke,
        "_list_tree",
        lambda root_pid, tracked=None, **kwargs: _recorded_tree(pid_dir, root_pid, tracked, **kwargs),
    )


def _script_client(tmp_path, body: str, strict: bool):
    script = tmp_path / "server.py"
    script.write_text(textwrap.dedent(body))
    process = subprocess.Popen([sys.executable, str(script)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               text=True, encoding="utf-8")
    return process, smoke.StdioClient(process, strict_stdout=strict)


def _raw_client(tmp_path, lines: list[str], strict: bool, after: list[str] = ()):
    return _script_client(tmp_path, f"""
        import json, sys
        for line in {lines!r}:
            print(line, flush=True)
        request = json.loads(sys.stdin.readline())
        print(json.dumps({{"jsonrpc": "2.0", "id": request["id"], "result": {{"ok": True}}}}), flush=True)
        for line in {list(after)!r}:
            print(line, flush=True)
    """, strict)


def _stop(process: subprocess.Popen) -> None:
    if process.stdin is not None and not process.stdin.closed:
        try:
            process.stdin.close()
        except OSError:
            pass
    if process.poll() is None:
        process.kill()
    process.wait(timeout=10)


@pytest.mark.parametrize("lines, message", [
    (["Resolved 12 packages in 3ms"], "non-JSON line"),
    (["[1, 2]"], "non-object JSON"),
    (["x" * 500], "non-JSON line"),
    ([""], "blank line"),
    (["   "], "blank line"),
    (['{"level": "info", "msg": "ready"}'], "not JSON-RPC 2.0"),
    (['{"jsonrpc": "1.0", "id": 1, "result": {}}'], "not JSON-RPC 2.0"),
    (['{"jsonrpc": "2.0"}'], "not JSON-RPC 2.0"),
    (['{"jsonrpc": "2.0", "id": 42}'], "not JSON-RPC 2.0"),
    (['{"jsonrpc": "2.0", "result": {}}'], "not JSON-RPC 2.0"),
    (['{"jsonrpc": "2.0", "id": null, "result": {}}'], "not JSON-RPC 2.0"),
    (['{"jsonrpc": "2.0", "id": true, "result": {}}'], "not JSON-RPC 2.0"),
    (['{"jsonrpc": "2.0", "id": 1, "result": 123}'], "not JSON-RPC 2.0"),
    (['{"jsonrpc": "2.0", "id": 1, "result": {}, "error": {"code": -1, "message": "x"}}'], "not JSON-RPC 2.0"),
    (['{"jsonrpc": "2.0", "id": 1, "method": "ping", "result": {}}'], "not JSON-RPC 2.0"),
    (['{"jsonrpc": "2.0", "method": ""}'], "not JSON-RPC 2.0"),
    (['{"jsonrpc": "2.0", "method": "notifications/message", "params": null}'], "not JSON-RPC 2.0"),
    (['{"jsonrpc": "2.0", "method": "notifications/message", "params": []}'], "not JSON-RPC 2.0"),
    (['{"jsonrpc": "2.0", "id": 1, "result": {"x": NaN}}'], "non-JSON line"),
    (['{"jsonrpc": "2.0", "id": 1, "result": {"x": Infinity}}'], "non-JSON line"),
    (['{"jsonrpc": "2.0", "id": 1, "result": {"x": -Infinity}}'], "non-JSON line"),
    (['{"jsonrpc": "2.0", "id": 1, "error": {"code": "bad", "message": "x"}}'], "not JSON-RPC 2.0"),
    (['{"level": "' + "y" * 500 + '"}'], "not JSON-RPC 2.0"),
])
def test_strict_stdout_rejects_stray_lines_before_the_reply(tmp_path, lines, message):
    process, client = _raw_client(tmp_path, lines, strict=True)
    try:
        started = time.monotonic()
        with pytest.raises(RuntimeError, match=message) as error:
            client.request("ping", timeout=30)
        assert time.monotonic() - started < 5
        assert len(str(error.value)) < 300
    finally:
        _stop(process)


def test_default_stdout_still_skips_stray_lines(tmp_path):
    process, client = _raw_client(tmp_path, ["Resolved 12 packages in 3ms", "", '{"level": "info", "msg": "ready"}'],
                                  strict=False)
    try:
        assert client.request("ping") == {"ok": True}
    finally:
        _stop(process)

    # Permissive MCPB mode still tolerates CR-separated progress banners before an LF-terminated reply,
    # CRLF replies followed by drain_strict(), and valid LF JSON with embedded CR whitespace.
    process2, client2 = _script_client(tmp_path, """
        import json, sys
        request = json.loads(sys.stdin.readline())
        sys.stdout.buffer.write(
            b"starting\\r"
            + json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": {"ok": True}}).encode() + b"\\n"
        )
        sys.stdout.buffer.flush()
    """, strict=False)
    try:
        assert client2.request("ping", timeout=5) == {"ok": True}
    finally:
        _stop(process2)

    process3, client3 = _script_client(tmp_path, """
        import json, sys
        request = json.loads(sys.stdin.readline())
        sys.stdout.buffer.write(
            json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": {"ok": True}}).encode() + b"\\r\\n"
        )
        sys.stdout.buffer.flush()
    """, strict=False)
    try:
        assert client3.request("ping", timeout=5) == {"ok": True}
        client3.drain_strict(timeout=5)
    finally:
        _stop(process3)

    process4, client4 = _script_client(tmp_path, """
        import json, sys
        request = json.loads(sys.stdin.readline())
        payload = ('{"jsonrpc": "2.0",\\r "id": ' + str(request["id"]) + ', "result": {"ok": true}}\\n').encode()
        sys.stdout.buffer.write(payload)
        sys.stdout.buffer.flush()
    """, strict=False)
    try:
        assert client4.request("ping", timeout=5) == {"ok": True}
        client4.drain_strict(timeout=5)
    finally:
        _stop(process4)


def test_permissive_queued_segments_enforce_request_deadline(monkeypatch, tmp_path):
    process, client = _script_client(tmp_path, """
        import json, sys
        request = json.loads(sys.stdin.readline())
        sys.stdout.buffer.write(
            b"starting\\r"
            + json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": {"ok": True}}).encode() + b"\\n"
        )
        sys.stdout.buffer.flush()
    """, strict=False)
    try:
        ticks = iter([0.0, 0.1, 0.2, 2.0, 2.0])
        monkeypatch.setattr(smoke.StdioClient.__init__.__globals__["time"], "monotonic", lambda: next(ticks, 2.0))
        with pytest.raises(smoke.SmokeFailure, match="no reply from server within 1s"):
            client.request("ping", timeout=1)
    finally:
        _stop(process)


def test_strict_stdout_accepts_notifications_before_the_reply(tmp_path):
    process, client = _raw_client(tmp_path, ['{"jsonrpc": "2.0", "method": "notifications/message", "params": {}}'],
                                  strict=True)
    try:
        assert client.request("ping") == {"ok": True}
    finally:
        _stop(process)


@pytest.mark.parametrize("strict", [True, False])
def test_chattering_notifications_cannot_extend_the_request_deadline(tmp_path, strict):
    process, client = _script_client(tmp_path, """
        import json, time
        end = time.monotonic() + 10
        while time.monotonic() < end:
            print(json.dumps({"jsonrpc": "2.0", "method": "notifications/progress", "params": {}}), flush=True)
            time.sleep(0.05)
    """, strict)
    try:
        started = time.monotonic()
        with pytest.raises(smoke.SmokeFailure, match="no reply from server within 0.3s"):
            client.request("ping", timeout=0.3)
        assert 0.25 <= time.monotonic() - started < 2
    finally:
        _stop(process)


@pytest.mark.parametrize("strict", [True, False])
def test_unreadable_stdout_fails_at_once_instead_of_timing_out(tmp_path, strict):
    process, client = _script_client(tmp_path, """
        import sys, time
        sys.stdin.readline()
        sys.stdout.buffer.write(b"\\xff\\xfe\\n")
        sys.stdout.buffer.flush()
        time.sleep(30)
    """, strict)
    try:
        started = time.monotonic()
        with pytest.raises(RuntimeError, match="failed reading server stdout"):
            client.request("ping", timeout=30)
        assert time.monotonic() - started < 1
        # The failure sticks: a later drain cannot mistake the end of the stream for a clean EOF.
        with pytest.raises(RuntimeError, match="failed reading server stdout"):
            client.drain_strict(timeout=1)
    finally:
        _stop(process)


def test_drain_accepts_json_rpc_through_eof(tmp_path):
    process, client = _raw_client(tmp_path, [], strict=True, after=[
        '{"jsonrpc": "2.0", "method": "notifications/message", "params": {}}',
        '{"jsonrpc": "2.0", "id": "srv-1", "method": "ping"}',
        '{"jsonrpc": "2.0", "id": null, "error": {"code": -32700, "message": "parse error"}}',
    ])
    try:
        assert client.request("ping") == {"ok": True}
        client.drain_strict(timeout=5)
        client.drain_strict(timeout=5)  # EOF is remembered
    finally:
        _stop(process)


@pytest.mark.parametrize("line, message", [
    ("trailing junk", "non-JSON line"),
    ("", "blank line"),
    ("   ", "blank line"),
    ('{"level": "info"}', "not JSON-RPC 2.0"),
    ('{"jsonrpc": "2.0", "id": 42}', "not JSON-RPC 2.0"),
    ('{"jsonrpc": "2.0", "method": "notifications/message", "params": null}', "not JSON-RPC 2.0"),
    ('{"jsonrpc": "2.0", "id": 2, "result": {"x": NaN}}', "non-JSON line"),
])
def test_drain_rejects_trailing_stdout(tmp_path, line, message):
    process, client = _raw_client(tmp_path, [], strict=False, after=[line])
    try:
        assert client.request("ping") == {"ok": True}
        with pytest.raises(RuntimeError, match=message):
            client.drain_strict(timeout=5)
    finally:
        _stop(process)


def test_strict_stdout_rejects_unterminated_frames_during_request_and_drain(tmp_path):
    # Unterminated reply (no trailing newline before EOF) fails strict request().
    process, client = _script_client(tmp_path, """
        import json, sys
        request = json.loads(sys.stdin.readline())
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": {"ok": True}}))
        sys.stdout.flush()
    """, strict=True)
    try:
        with pytest.raises(RuntimeError, match="unterminated line"):
            client.request("ping", timeout=5)
    finally:
        _stop(process)

    # Valid reply followed by an unterminated trailing notification fails drain_strict().
    process2, client2 = _script_client(tmp_path, """
        import json, sys
        request = json.loads(sys.stdin.readline())
        print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": {"ok": True}}), flush=True)
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/message", "params": {}}))
        sys.stdout.flush()
    """, strict=True)
    try:
        assert client2.request("ping", timeout=5) == {"ok": True}
        with pytest.raises(RuntimeError, match="unterminated line"):
            client2.drain_strict(timeout=5)
    finally:
        _stop(process2)

    # Lone CR is never translated into an LF delimiter on real pipes (both request and drain).
    process3, client3 = _script_client(tmp_path, """
        import json, sys
        request = json.loads(sys.stdin.readline())
        sys.stdout.buffer.write(
            json.dumps({"jsonrpc": "2.0", "method": "notifications/message"}).encode() + b"\\r"
            + json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": {"ok": True}}).encode() + b"\\n"
        )
        sys.stdout.buffer.flush()
    """, strict=True)
    try:
        with pytest.raises(RuntimeError, match="non-JSON line"):
            client3.request("ping", timeout=5)
    finally:
        _stop(process3)

    process4, client4 = _script_client(tmp_path, """
        import json, sys
        request = json.loads(sys.stdin.readline())
        sys.stdout.buffer.write(
            json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": {"ok": True}}).encode() + b"\\n"
            + json.dumps({"jsonrpc": "2.0", "method": "notifications/message"}).encode() + b"\\r"
        )
        sys.stdout.buffer.flush()
    """, strict=True)
    try:
        assert client4.request("ping", timeout=5) == {"ok": True}
        with pytest.raises(RuntimeError, match="unterminated line"):
            client4.drain_strict(timeout=5)
    finally:
        _stop(process4)


def test_drain_fails_when_stdout_never_reaches_eof(tmp_path):
    process, client = _script_client(tmp_path, "import time; time.sleep(30)\n", strict=True)
    try:
        started = time.monotonic()
        with pytest.raises(RuntimeError, match="did not reach EOF within 0.3s"):
            client.drain_strict(timeout=0.3)
        assert time.monotonic() - started < 2
    finally:
        _stop(process)


PS_OUTPUT = """\
    1     0     1 Ss   Sat Dec 12 17:00:00 2026
  100     1   100 Ss   Sat Dec 12 17:00:01 2026
  200   100   100 S    Sat Dec 12 17:00:02 2026
  300   200   100 R+   Sat Dec 12 17:00:03 2026
  301   200   100 Z    Sat Dec 12 17:00:04 2026
  400     1   400 Ss   Sat Dec 12 17:00:05 2026
  500   400   400 S    Sat Dec 12 17:00:06 2026
  600   300   600 SN   Sat Dec 12 17:00:07 2026
  650   600   600 S    Sat Dec 12 17:00:08 2026
  700     1   100 S    Sat Dec 12 17:00:09 2026
  701     1   100 Z+   Sat Dec 12 17:00:10 2026
  710   700   710 S    Sat Dec 12 17:00:11 2026
  800   100   800 Z    Sat Dec 12 17:00:12 2026
garbage line
  900   100
"""


def test_parse_process_tree_counts_group_and_tree_members_but_not_zombies():
    # 600 left the group but is still under 300; 700 was reparented to init but
    # stays in group 100; 710 is under 700; 301, 701 and 800 are zombies.
    assert set(smoke._parse_process_tree(100, PS_OUTPUT)) == {200, 300, 600, 650, 700, 710}
    assert set(smoke._parse_process_tree(300, PS_OUTPUT)) == {600, 650}
    assert set(smoke._parse_process_tree(400, PS_OUTPUT)) == {500}
    assert smoke._parse_process_tree(650, PS_OUTPUT) == {}
    assert smoke._parse_process_tree(999, PS_OUTPUT) == {}

    # Once parent 100 exits, an out-of-group descendant reparented to init (ppid 1, pgid 600)
    # is matched ONLY when its start identity matches; a reused PID with a different start time is ignored.
    t600 = "Sat Dec 12 17:00:07 2026"
    t650 = "Sat Dec 12 17:00:08 2026"
    t800 = "Sat Dec 12 17:00:12 2026"
    reparented = (
        f"    1     0     1 Ss   Sat Dec 12 17:00:00 2026\n"
        f"  600     1   600 SN   {t600}\n"
        f"  650   600   600 S    {t650}\n"
        f"  800     1   800 Z    {t800}\n"
    )
    assert smoke._parse_process_tree(100, reparented) == {}
    assert smoke._parse_process_tree(100, reparented, tracked={600: t600, 800: t800, 999: "other"}) == {
        600: t600, 650: t650,
    }
    # PID reuse: PID 600 now belongs to an unrelated process with a newer start timestamp.
    reused = "    1     0     1 Ss   Sat Dec 12 17:00:00 2026\n  600     1   600 S    Sat Dec 12 17:00:59 2026\n"
    assert smoke._parse_process_tree(100, reused, tracked={600: t600}) == {}

    # Launcher PID reuse: after launcher 100 is reaped, a replacement leader at PID 100 (and its child 650)
    # must NOT be selected when include_root_group=False (used by _kill_tracked) or when root_reaped=True.
    reused_launcher = (
        "    1     0     1 Ss   Sat Dec 12 17:00:00 2026\n"
        "  100     1   100 Ss   Sat Dec 12 17:01:00 2026\n"
        "  650   100   100 S    Sat Dec 12 17:01:01 2026\n"
    )
    assert smoke._parse_process_tree(100, reused_launcher, tracked={600: t600}, include_root_group=False) == {}
    assert smoke._parse_process_tree(100, reused_launcher, tracked={600: t600}, root_reaped=True) == {}


@POSIX_ONLY
def test_wait_tree_gone_latches_group_disowned_across_polls(monkeypatch):
    # Two-poll probe: poll 1 sees replacement leader 100 and its child 650 (plus our survivor 600);
    # poll 2 sees replacement leader 100 gone while unrelated child 650 remains in pgid 100 and 600 exited.
    # _wait_tree_gone must keep include_root_group latched False on poll 2 and never admit 650.
    t600 = "Sat Dec 12 17:00:07 2026"
    poll1 = (
        "    1     0     1 Ss   Sat Dec 12 17:00:00 2026\n"
        "  100     1   100 Ss   Sat Dec 12 17:01:00 2026\n"
        "  650   100   100 S    Sat Dec 12 17:01:01 2026\n"
        f"  600     1   600 SN   {t600}\n"
    )
    poll2 = (
        "    1     0     1 Ss   Sat Dec 12 17:00:00 2026\n"
        "  650     1   100 S    Sat Dec 12 17:01:01 2026\n"
    )
    outputs = iter([poll1, poll2])
    monkeypatch.setattr(
        smoke.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, next(outputs), ""),
    )
    tracked = {600: t600}
    assert smoke._wait_tree_gone(100, timeout_s=5, tracked=tracked, root_reaped=True) == {}
    assert tracked == {}


@POSIX_ONLY
@pytest.mark.parametrize("use_waitid", [True, False])
def test_nonzero_launcher_exit_skips_killpg_and_cleans_up_shutdown_helper(monkeypatch, tmp_path, use_waitid):
    # Nonzero launcher exit after wait() reaps the launcher must never call os.killpg on the old PGID,
    # while still capturing and cleaning up a helper spawned during shutdown (both with WNOWAIT and
    # on the wait()-fallback path without waitid, even when the pre-EOF snapshot was empty).
    if not use_waitid:
        monkeypatch.delattr(smoke.os, "waitid", raising=False)
    killpg_calls = []
    monkeypatch.setattr(smoke.os, "killpg", lambda pgid, sig: killpg_calls.append((pgid, sig)))
    helper_record = tmp_path / "helper.pid"
    real_list_tree = smoke._list_tree
    pre_eof_skipped = False

    def list_after_empty_pre_eof(root_pid, tracked=None, **kwargs):
        nonlocal pre_eof_skipped
        if not pre_eof_skipped:
            pre_eof_skipped = True
            return {}
        if not _ps_blocked():
            return real_list_tree(root_pid, tracked, **kwargs)
        # Seatbelt fallback without ps: mirror real group discovery while root is pinned.
        if not helper_record.exists():
            return {}
        hpid = int(helper_record.read_text().strip())
        if not _pid_is_live(hpid):
            return {}
        ident = f"helper-{hpid}"
        tracked_map = tracked or {}
        if kwargs.get("include_root_group", True) or tracked_map.get(hpid) == ident:
            return {hpid: ident}
        return {}

    monkeypatch.setattr(smoke, "_list_tree", list_after_empty_pre_eof)
    script = tmp_path / "nonzero_launcher.py"
    script.write_text(textwrap.dedent(f"""
        import json, subprocess, sys
        for line in sys.stdin:
            msg = json.loads(line)
            if "id" not in msg:
                continue
            if msg["method"] == "initialize":
                res = {{"serverInfo": {{"name": "fake", "version": {PIN!r}}}}}
            else:
                res = {{"tools": [{{"name": n}} for n in {sorted(smoke.PUBLISHED_TOOLS)!r}]}}
            print(json.dumps({{"jsonrpc": "2.0", "id": msg["id"], "result": res}}), flush=True)
        helper = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        )
        with open({str(helper_record)!r}, "w") as f:
            f.write(str(helper.pid))
        sys.exit(7)
    """))
    with pytest.raises(smoke.SmokeFailure, match="launcher exited with status 7"):
        smoke.launch([sys.executable, str(script)], dict(os.environ), tmp_path, PIN, timeout_s=5)
    assert killpg_calls == []
    helper_pid = int(helper_record.read_text().strip())
    assert _all_gone({helper_pid})

    # If the fallback post-reap scan fails, launch() preserves both the nonzero exit status and scan error.
    if not use_waitid:
        calls = 0

        def fail_post_reap(root_pid, tracked=None, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                return {}
            raise smoke.SmokeFailure("cannot list processes with ps: timed out")

        monkeypatch.setattr(smoke, "_list_tree", fail_post_reap)
        with pytest.raises(smoke.SmokeFailure) as exc:
            smoke.launch([sys.executable, str(script)], dict(os.environ), tmp_path, PIN, timeout_s=5)
        assert "launcher exited with status 7" in str(exc.value)
        assert "cannot list processes with ps: timed out" in str(exc.value)
        # Clean up the helper spawned by the second run of script.
        second_helper = int(helper_record.read_text().strip())
        if second_helper != helper_pid:
            try:
                os.kill(second_helper, signal.SIGKILL)
            except ProcessLookupError:
                pass
            assert _all_gone({second_helper})


@POSIX_ONLY
def test_terminate_tree_skips_unpinned_snapshot_when_launcher_already_exited_before_terminate(monkeypatch, tmp_path):
    # If the launcher exits before process.terminate() polls/reaps it, _wait_exit_pinned must report
    # pinned=False so terminate_tree does NOT run a root-PID/PGID snapshot against a possibly reused PID.
    process = smoke._spawn([sys.executable, "-c", "pass"], tmp_path, dict(os.environ))
    try:
        # Let the child exit into a zombie so process.terminate()'s internal poll() reaps it immediately.
        deadline = time.monotonic() + 5
        while _pid_is_live(process.pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        list_calls = []

        def record_list(root_pid, tracked=None, **kwargs):
            list_calls.append(dict(kwargs))
            # Simulate a replacement process reusing process.pid (must be rejected when root_reaped=True).
            reused = (
                "    1     0     1 Ss   Sat Dec 12 17:00:00 2026\n"
                f"  {root_pid}     1   {root_pid} Ss   Sat Dec 12 17:05:00 2026\n"
                f"  650   {root_pid}   {root_pid} S    Sat Dec 12 17:05:01 2026\n"
            )
            return smoke._parse_process_tree(root_pid, reused, tracked, **kwargs)

        monkeypatch.setattr(smoke, "_list_tree", record_list)
        tracked: dict[int, str] = {}
        smoke.terminate_tree(process, timeout_s=5, tracked=tracked)
        assert process.returncode == 0
        # Every scan ran with root_reaped=True; no unpinned pre-reap snapshot admitted PID 650.
        assert list_calls and all(call.get("root_reaped") is True for call in list_calls)
        assert tracked == {}
    finally:
        smoke._cleanup(process, clean_exit=True)


@POSIX_ONLY
def test_zombie_test_helpers_ignore_unreaped_zombies(monkeypatch, pid_dir):
    if not Path("/proc").is_dir() and _ps_blocked():
        pytest.skip("neither /proc nor ps is available in this sandbox")
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        # Wait briefly for the child to exit without reaping it so it becomes a real zombie.
        deadline = time.monotonic() + 5
        while _pid_is_live(child.pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not _pid_is_live(child.pid)
        assert _all_gone({child.pid}, timeout_s=0.2)
        (pid_dir / str(os.getpid())).write_text(f"{child.pid}\n")
        assert _recorded_tree(pid_dir, os.getpid()) == {}
    finally:
        child.wait(timeout=5)

    # On the POSIX ps fallback, a failed ps for a still-living PID must raise rather than certifying it gone.
    if not Path("/proc").is_dir():
        monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 2, "", "bad ps"))
        with pytest.raises(RuntimeError, match="ps failed to inspect live pid"):
            _pid_is_live(os.getpid())


@pytest.mark.parametrize("state, counted", [("Z", False), ("Z+", False), ("Zs", False),
                                            ("S", True), ("R", True), ("SN", True), ("S+", True)])
def test_parse_process_tree_ignores_only_zombies(state, counted):
    # A reparented group member (ppid 1) still counts unless it is a zombie.
    t200 = "Sat Dec 12 17:00:02 2026"
    output = f"  100     1   100 Ss   Sat Dec 12 17:00:01 2026\n  200     1   100 {state}    {t200}\n"
    assert smoke._parse_process_tree(100, output) == ({200: t200} if counted else {})


@POSIX_ONLY
def test_list_tree_runs_ps(monkeypatch):
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, PS_OUTPUT, "")

    monkeypatch.setattr(smoke.subprocess, "run", fake_run)
    assert set(smoke._list_tree(200)) == {300, 600, 650}
    assert calls == [["ps", "-eo", "pid=,ppid=,pgid=,stat=,lstart="]]


@POSIX_ONLY
@pytest.mark.parametrize("outcome", [FileNotFoundError("ps"), subprocess.CompletedProcess([], 1, "", "denied")])
def test_list_tree_fails_loudly_when_ps_fails_on_posix(monkeypatch, outcome):
    def fake_run(command, **kwargs):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(smoke.subprocess, "run", fake_run)
    with pytest.raises(smoke.SmokeFailure, match="ps"):
        smoke._list_tree(1)


def test_process_tree_checks_are_skipped_only_on_windows(monkeypatch):
    monkeypatch.setattr(smoke.os, "name", "nt")
    assert smoke._list_tree(1) is None
    assert smoke._wait_tree_gone(1, 0.1) == {}


def test_wait_tree_gone_polls_the_live_tree(monkeypatch):
    seen_tracked = []
    snapshots = iter([{5: "t5", 6: "t6"}, {5: "t5"}, {}])

    def fake_list(root_pid, tracked=None, **kwargs):
        seen_tracked.append(dict(tracked or {}))
        return next(snapshots)

    monkeypatch.setattr(smoke, "_list_tree", fake_list)
    tracked = {5: "t5", 6: "t6", 7: "t7"}
    assert smoke._wait_tree_gone(1, 5, tracked=tracked) == {}
    assert tracked == {}
    assert seen_tracked == [{5: "t5", 6: "t6", 7: "t7"}, {5: "t5", 6: "t6"}, {5: "t5"}]
    monkeypatch.setattr(smoke, "_list_tree", lambda root_pid, tracked=None, **kwargs: {5: "t5"})
    started = time.monotonic()
    assert smoke._wait_tree_gone(1, 0.3) == {5: "t5"}
    assert time.monotonic() - started < 3


@POSIX_ONLY
def test_kill_tracked_signals_newly_discovered_children_and_reports_unstoppable_survivors(monkeypatch):
    monkeypatch.setattr(smoke, "KILL_GRACE_SECONDS", 0.1)
    sent = []
    monkeypatch.setattr(smoke.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    # Poll 1: parent 600 alive. Poll 2: 600 exited after spawning child 650. Poll 3: 650 exited.
    snapshots = iter([{600: "t600"}, {650: "t650"}, {}])
    seen_flags = []

    def fake_list(root_pid, tracked=None, **kwargs):
        seen_flags.append(kwargs.get("include_root_group"))
        return next(snapshots)

    monkeypatch.setattr(smoke, "_list_tree", fake_list)
    smoke._kill_tracked({600: "t600"}, root_pid=100)
    assert sent == [(600, signal.SIGTERM), (650, signal.SIGTERM)]
    assert seen_flags == [False, False, False]

    # Two successive live descendants with the same PID and different start identities both receive SIGTERM.
    sent.clear()
    same_pid_snapshots = iter([{600: "t1"}, {600: "t2"}, {}])
    monkeypatch.setattr(smoke, "_list_tree", lambda root_pid, tracked=None, **kwargs: next(same_pid_snapshots))
    smoke._kill_tracked({600: "t1"}, root_pid=100)
    assert sent == [(600, signal.SIGTERM), (600, signal.SIGTERM)]

    # If a survivor persists after SIGTERM + SIGKILL grace, cleanup raises SmokeFailure.
    sent.clear()
    monkeypatch.setattr(smoke, "_list_tree", lambda root_pid, tracked=None, **kwargs: {700: "t700"})
    with pytest.raises(smoke.SmokeFailure, match="cleanup could not stop surviving processes \\[700\\]"):
        smoke._kill_tracked({700: "t700"}, root_pid=100)
    assert sent == [(700, signal.SIGTERM), (700, signal.SIGKILL)]


@POSIX_ONLY
def test_cleanup_inspection_error_still_closes_stdin_reaps_and_preserves_primary_error(
    monkeypatch, fake_launcher, tmp_path
):
    # Inject a ps failure during _kill_tracked after a SIGTERM teardown failure (while stdin is still
    # open): stdin must still close, the launcher must still be reaped, and both errors must be preserved.
    real_spawn = smoke._spawn
    spawned = []

    def track_spawn(*args, **kwargs):
        proc = real_spawn(*args, **kwargs)
        spawned.append(proc)
        return proc

    fail_cleanup = False
    orig_check = smoke._check_no_orphans

    def check_then_arm(*args, **kwargs):
        nonlocal fail_cleanup
        try:
            return orig_check(*args, **kwargs)
        finally:
            fail_cleanup = True

    def flaky_list(root_pid, tracked=None, **kwargs):
        if fail_cleanup:
            raise smoke.SmokeFailure("cannot list processes with ps: boom")
        return {999999: "fake-start"}

    monkeypatch.setattr(smoke, "_spawn", track_spawn)
    monkeypatch.setattr(smoke, "_check_no_orphans", check_then_arm)
    monkeypatch.setattr(smoke, "_list_tree", flaky_list)
    with pytest.raises(smoke.SmokeFailure) as exc:
        smoke.launch(fake_launcher(PIN, "--linger"), dict(os.environ), tmp_path, PIN, timeout_s=0.3, sigterm=True)
    assert "still alive" in str(exc.value)
    assert "cleanup also failed: cannot list processes with ps: boom" in str(exc.value)
    assert len(spawned) == 1
    assert spawned[0].stdin.closed
    assert spawned[0].poll() is not None

    # A non-SmokeFailure exception from _cleanup (such as TimeoutExpired on the final wait) also preserves
    # the primary failure message.
    monkeypatch.setattr(smoke, "_list_tree", lambda root_pid, tracked=None, **kwargs: {})
    real_cleanup = smoke._cleanup

    def cleanup_timeout(process, clean_exit, tracked=None):
        real_cleanup(process, clean_exit, tracked=tracked)
        raise subprocess.TimeoutExpired(["launcher"], 10)

    monkeypatch.setattr(smoke, "_cleanup", cleanup_timeout)
    with pytest.raises(smoke.SmokeFailure) as exc2:
        smoke.launch(fake_launcher("0.0.1"), dict(os.environ), tmp_path, PIN, timeout_s=5)
    assert "does not match plugin pin" in str(exc2.value)
    assert "cleanup also failed:" in str(exc2.value)


@POSIX_ONLY
def test_spawn_isolates_the_launcher_and_its_server_in_one_process_group(fake_launcher, pid_dir, tmp_path):
    process = smoke._spawn(fake_launcher(PIN), tmp_path, dict(os.environ))
    try:
        smoke.StdioClient(process, strict_stdout=True).request("initialize")
        assert os.getpgid(process.pid) == process.pid != os.getpgid(0)
        server = _recorded_tree(pid_dir, process.pid)
        assert len(server) == 1
    finally:
        smoke._cleanup(process, clean_exit=False)
    assert _all_gone(server)


@POSIX_ONLY
def test_list_tree_sees_a_real_grandchild(fake_launcher, pid_dir, tmp_path):
    if _ps_blocked():
        pytest.skip("this sandbox refuses to exec ps; CI runs this check")
    process = smoke._spawn(fake_launcher(PIN), tmp_path, dict(os.environ))
    try:
        smoke.StdioClient(process, strict_stdout=True).request("initialize")
        assert set(smoke._list_tree(process.pid)) == set(_recorded_tree(pid_dir, process.pid))
    finally:
        smoke._cleanup(process, clean_exit=False)
    assert smoke._wait_tree_gone(process.pid, 5) == {}


@POSIX_ONLY
def test_real_ps_catches_out_of_group_survivor_across_reparenting(fake_launcher, pid_dir, tmp_path):
    if _ps_blocked():
        pytest.skip("this sandbox refuses to exec ps; CI runs this check")
    with pytest.raises(smoke.SmokeFailure, match="after SIGTERM to the launcher: processes .* still alive"):
        smoke.launch(
            fake_launcher(PIN, "--detach-group", "--close-stdout-after-tools", "--linger", policy="abandon"),
            dict(os.environ), tmp_path, PIN, timeout_s=1, sigterm=True,
        )
    pids = _recorded_pids(pid_dir)
    assert len(pids) == 1
    assert _all_gone(pids)


@POSIX_ONLY
def test_normal_close_passes_and_counts_the_supervised_server(process_tree, fake_launcher, tmp_path):
    result = smoke.launch(fake_launcher(PIN), dict(os.environ), tmp_path, PIN, timeout_s=5)
    assert result["version"] == PIN
    assert result["tools"] == smoke.PUBLISHED_TOOLS
    assert result["descendants"] == 1


@POSIX_ONLY
@pytest.mark.parametrize("sigterm", [False, True])
def test_clean_exit_sends_no_signal_during_cleanup(monkeypatch, process_tree, fake_launcher, tmp_path, sigterm):
    sent = []
    kill, killpg = os.kill, os.killpg
    monkeypatch.setattr(smoke.os, "kill", lambda pid, sig: (sent.append(("kill", sig)), kill(pid, sig))[1])
    monkeypatch.setattr(smoke.os, "killpg", lambda pid, sig: (sent.append(("killpg", sig)), killpg(pid, sig))[1])
    server_args = ("--linger",) if sigterm else ()
    smoke.launch(fake_launcher(PIN, *server_args), dict(os.environ), tmp_path, PIN, timeout_s=5, sigterm=sigterm)
    # Only the SIGTERM under test, if any; the reaped launcher's pid and group are never signalled again.
    assert sent == ([("kill", signal.SIGTERM)] if sigterm else [])


def test_launch_rejects_a_server_that_advertises_mcp_skills(process_tree, fake_launcher, tmp_path):
    capabilities = json.dumps({"tools": {}, "extensions": {"io.modelcontextprotocol/skills": {"directoryRead": True}}})
    with pytest.raises(smoke.SmokeFailure, match="advertises io.modelcontextprotocol/skills"):
        smoke.launch(fake_launcher(PIN, "--capabilities", capabilities), dict(os.environ), tmp_path, PIN, timeout_s=5)


@POSIX_ONLY
@pytest.mark.parametrize("capabilities", [{"tools": {}}, {"extensions": {}}, {"extensions": {"example/other": {}}}])
def test_launch_accepts_capabilities_without_mcp_skills(process_tree, fake_launcher, tmp_path, capabilities):
    result = smoke.launch(fake_launcher(PIN, "--capabilities", json.dumps(capabilities)), dict(os.environ),
                          tmp_path, PIN, timeout_s=5)
    assert result["version"] == PIN


def test_launch_rejects_wrong_server_version(process_tree, fake_launcher, tmp_path):
    with pytest.raises(smoke.SmokeFailure, match="does not match plugin pin"):
        smoke.launch(fake_launcher("0.0.1"), dict(os.environ), tmp_path, PIN, timeout_s=5)


@POSIX_ONLY
@pytest.mark.parametrize("server_args, error, message", [
    (("0.0.1",), smoke.SmokeFailure, "does not match plugin pin"),
    ((PIN, "--junk-once", "{marker}"), RuntimeError, "non-JSON line"),
])
def test_early_handshake_failure_kills_the_abandoned_server(process_tree, fake_launcher, pid_dir, tmp_path,
                                                            server_args, error, message):
    # The parent abandons its server on SIGTERM and the server outlives stdin,
    # so only the process-group kill can stop it.
    args = [arg.format(marker=tmp_path / "junk") for arg in server_args]
    with pytest.raises(error, match=message):
        smoke.launch(fake_launcher(*args, "--linger", policy="abandon"), dict(os.environ), tmp_path, PIN,
                     timeout_s=5)
    pids = _recorded_pids(pid_dir)
    assert len(pids) == 1
    assert _all_gone(pids)


@POSIX_ONLY
def test_cleanup_escalates_to_sigkill_for_a_server_ignoring_sigterm(monkeypatch, process_tree, fake_launcher,
                                                                    pid_dir, tmp_path):
    monkeypatch.setattr(smoke, "KILL_GRACE_SECONDS", 0.3)
    with pytest.raises(smoke.SmokeFailure, match="does not match plugin pin"):
        smoke.launch(fake_launcher("0.0.1", "--linger", "--ignore-term", policy="abandon"), dict(os.environ),
                     tmp_path, PIN, timeout_s=5)
    pids = _recorded_pids(pid_dir)
    assert len(pids) == 1
    assert _all_gone(pids)


@POSIX_ONLY
def test_normal_close_catches_and_kills_a_process_spawned_during_shutdown(process_tree, fake_launcher, pid_dir,
                                                                          tmp_path):
    with pytest.raises(smoke.SmokeFailure, match="after stdin closed: processes .* still alive"):
        smoke.launch(fake_launcher(PIN, "--spawn-on-eof"), dict(os.environ), tmp_path, PIN, timeout_s=1)
    pids = _recorded_pids(pid_dir)
    assert len(pids) == 2  # the server and the helper it started while shutting down
    assert _all_gone(pids)


@POSIX_ONLY
@pytest.mark.parametrize("server_args, sigterm, message", [
    (("--at-eof", "trailing junk"), False, "non-JSON line"),
    (("--at-eof", '{"level": "info"}'), False, "not JSON-RPC 2.0"),
    (("--at-eof", '{"jsonrpc": "2.0", "id": 42}'), False, "not JSON-RPC 2.0"),
    (("--after-tools", "trailing junk"), False, "non-JSON line"),
    (("--after-tools", '{"level": "info"}'), True, "not JSON-RPC 2.0"),
    (("--after-tools", '{"jsonrpc": "2.0", "id": 42}'), True, "not JSON-RPC 2.0"),
])
def test_launch_rejects_stdout_written_after_tools_list(monkeypatch, process_tree, fake_launcher, tmp_path,
                                                        server_args, sigterm, message):
    # F03: once process teardown succeeded (parent reaped, tree empty), failing on trailing stdout
    # must preserve the drain failure and send zero cleanup signals to the old PGID.
    sent = []
    kill, killpg = os.kill, os.killpg
    monkeypatch.setattr(smoke.os, "kill", lambda pid, sig: (sent.append(("kill", sig)), kill(pid, sig))[1])
    monkeypatch.setattr(smoke.os, "killpg", lambda pid, sig: (sent.append(("killpg", sig)), killpg(pid, sig))[1])
    with pytest.raises(RuntimeError, match=message):
        smoke.launch(fake_launcher(PIN, *server_args), dict(os.environ), tmp_path, PIN, timeout_s=5,
                     sigterm=sigterm)
    assert sent == ([("kill", signal.SIGTERM)] if sigterm else [])


@POSIX_ONLY
def test_launch_catches_and_cleans_up_out_of_group_survivor_across_reparenting(
    process_tree, fake_launcher, pid_dir, tmp_path
):
    # F02 (SIGTERM path): server changes process group, closes stdout right after tools/list,
    # and survives parent exit after being reparented.
    with pytest.raises(smoke.SmokeFailure, match="after SIGTERM to the launcher: processes .* still alive"):
        smoke.launch(
            fake_launcher(PIN, "--detach-group", "--close-stdout-after-tools", "--linger", policy="abandon"),
            dict(os.environ), tmp_path, PIN, timeout_s=1, sigterm=True,
        )
    pids = _recorded_pids(pid_dir)
    assert len(pids) == 1
    assert _all_gone(pids)


@POSIX_ONLY
def test_normal_close_catches_and_cleans_up_detached_helper_after_parent_exits(
    process_tree, fake_launcher, pid_dir, tmp_path
):
    # F02 (normal-close path): observed grandchild starts in its own session/group with stdout closed;
    # server and parent exit 0 on stdin EOF, leaving the detached helper reparented and alive.
    with pytest.raises(smoke.SmokeFailure, match="after stdin closed: processes .* still alive"):
        smoke.launch(
            fake_launcher(PIN, "--detached-helper"),
            dict(os.environ), tmp_path, PIN, timeout_s=1, sigterm=False,
        )
    pids = _recorded_pids(pid_dir)
    assert len(pids) == 2
    assert _all_gone(pids)


@POSIX_ONLY
def test_sigterm_teardown_passes_when_parent_stops_its_child(process_tree, fake_launcher, tmp_path):
    result = smoke.launch(fake_launcher(PIN, "--linger"), dict(os.environ), tmp_path, PIN,
                          timeout_s=5, sigterm=True)
    assert result["descendants"] == 1


@POSIX_ONLY
def test_sigterm_teardown_fails_when_parent_abandons_an_eof_responsive_server(process_tree, fake_launcher,
                                                                              pid_dir, tmp_path):
    # No --linger: this server exits as soon as stdin closes, so the check passes
    # only if it keeps stdin open while waiting for the tree to exit.
    with pytest.raises(smoke.SmokeFailure, match="after SIGTERM to the launcher: processes .* still alive"):
        smoke.launch(fake_launcher(PIN, policy="abandon"), dict(os.environ), tmp_path, PIN, timeout_s=1,
                     sigterm=True)
    pids = _recorded_pids(pid_dir)
    assert len(pids) == 1
    assert _all_gone(pids)


@POSIX_ONLY
def test_terminate_tree_keeps_stdin_open_and_cleanup_kills_the_orphan(process_tree, fake_launcher, pid_dir,
                                                                      tmp_path):
    process = smoke._spawn(fake_launcher(PIN, policy="abandon"), tmp_path, dict(os.environ))
    server: dict[int, str] = {}
    try:
        smoke.StdioClient(process, strict_stdout=True).request("initialize")
        server = smoke._list_tree(process.pid)
        assert len(server) == 1
        with pytest.raises(smoke.SmokeFailure, match="still alive"):
            smoke.terminate_tree(process, timeout_s=1, tracked=server)
        assert process.returncode is not None and not process.stdin.closed
        # Still alive only because stdin is still open; cleanup must stop it via verified tracked identity.
        assert smoke._list_tree(process.pid) == server
    finally:
        smoke._cleanup(process, clean_exit=False, tracked=server)
    assert process.stdin.closed
    assert _all_gone(server)


@POSIX_ONLY
def test_sigterm_launch_requires_an_observed_child(monkeypatch, fake_launcher, tmp_path):
    monkeypatch.setattr(smoke, "_list_tree", lambda pid: set())
    with pytest.raises(smoke.SmokeFailure, match="observed no process"):
        smoke.launch(fake_launcher(PIN), dict(os.environ), tmp_path, PIN, timeout_s=5, sigterm=True)


def test_concurrent_launches_start_together_and_both_pass(process_tree, fake_launcher, tmp_path):
    rendezvous = tmp_path / "rendezvous"
    rendezvous.mkdir()
    # Each fake server blocks its initialize reply until the other has started,
    # so this passes only if both sessions really run at once.
    results = smoke.concurrent_launches(fake_launcher(PIN, "--rendezvous", str(rendezvous)),
                                        dict(os.environ), tmp_path, PIN, timeout_s=5)
    assert len(results) == 2
    assert len(list(rendezvous.iterdir())) == 2
    for result in results:
        assert result["version"] == PIN and result["tools"] == smoke.PUBLISHED_TOOLS
        assert result["descendants"] == (None if os.name == "nt" else 1)


def test_concurrent_launches_propagate_one_session_failure(process_tree, fake_launcher, tmp_path):
    marker = tmp_path / "junk-written"
    with pytest.raises(RuntimeError, match="non-JSON line"):
        smoke.concurrent_launches(fake_launcher(PIN, "--junk-once", str(marker)),
                                  dict(os.environ), tmp_path, PIN, timeout_s=5)
    assert marker.exists()


def test_concurrent_launches_propagate_version_mismatch(process_tree, fake_launcher, tmp_path):
    with pytest.raises(smoke.SmokeFailure, match="does not match plugin pin"):
        smoke.concurrent_launches(fake_launcher("0.0.1"), dict(os.environ), tmp_path, PIN, timeout_s=5)


@pytest.mark.parametrize("windows", [False, True])
def test_check_skips_sigterm_teardown_only_on_windows(monkeypatch, tmp_path, windows):
    plugin = tmp_path / "plugin"
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / "pyproject.toml").write_text(f'[project]\nname = "p"\ndependencies = ["dead-letter[mcp]=={PIN}"]\n')
    (plugin / ".claude-plugin" / "plugin.json").write_text(json.dumps({"version": "1.2.3"}))
    (plugin / ".mcp.json").write_text(json.dumps({"mcpServers": {"dead-letter": {
        "command": "uv", "args": ["run"], "env": {"UV_PROJECT_ENVIRONMENT": "${CLAUDE_PLUGIN_DATA}/venv-1.2.3"}}}}))
    data, concurrent_data = tmp_path / "data", tmp_path / "concurrent-data"
    attempts = []

    def fake_launch(command, environment, cwd, pin, *, timeout_s, sigterm=False):
        attempts.append(sigterm)
        venv = data / "venv-1.2.3"
        venv.mkdir(parents=True, exist_ok=True)
        if not (venv / "pyvenv.cfg").exists():
            (venv / "pyvenv.cfg").write_text("version_info = 3.12.13\n")
        return {"seconds": 1.0, "version": PIN, "tools": smoke.PUBLISHED_TOOLS, "descendants": None if windows else 1}

    def fake_concurrent(command, environment, cwd, pin, *, timeout_s):
        (concurrent_data / "venv-1.2.3").mkdir(parents=True)
        (concurrent_data / "venv-1.2.3" / "pyvenv.cfg").write_text("version_info = 3.12.13\n")
        return [{"seconds": 1.0, "descendants": None}] * 2

    monkeypatch.setattr(smoke, "launch", fake_launch)
    monkeypatch.setattr(smoke, "concurrent_launches", fake_concurrent)
    monkeypatch.setattr(smoke, "uv_version", lambda executable: "uv 0.0.0")
    monkeypatch.setattr(smoke.os, "name", "nt" if windows else "posix")
    result = smoke.check(plugin, tmp_path / "cache", data, tmp_path / "concurrent-cache", concurrent_data)
    monkeypatch.undo()
    if windows:
        assert attempts == [False, False]
        assert result["sigterm_teardown"] == "skipped"
        assert result["sigterm_teardown_reason"] == "POSIX SIGTERM check is not applicable on Windows"
        assert "sigterm" not in result["descendant_pids"]
    else:
        assert attempts == [False, False, True]
        assert result["sigterm_teardown"] == "passed"
        assert "sigterm_teardown_reason" not in result
        assert result["descendant_pids"]["sigterm"] == 1


def test_resolve_cache_dirs_defaults_to_separate_empty_temp_caches(tmp_path):
    cache, concurrent_cache = smoke.resolve_cache_dirs(tmp_path, env={})
    assert cache == tmp_path / "cache"
    assert concurrent_cache == tmp_path / "concurrent-cache"
    assert cache.is_dir() and concurrent_cache.is_dir()
    assert cache != concurrent_cache


def test_resolve_cache_dirs_reuses_shared_cache_env_and_creates_it(tmp_path):
    shared = tmp_path / "nested" / "plugin-smoke-uv-cache"
    cache, concurrent_cache = smoke.resolve_cache_dirs(tmp_path, env={"DEAD_LETTER_SMOKE_UV_CACHE_DIR": str(shared)})
    assert cache == shared and concurrent_cache == shared
    assert shared.is_dir()


def test_resolve_cache_dirs_treats_blank_env_as_unset(tmp_path):
    cache, concurrent_cache = smoke.resolve_cache_dirs(tmp_path, env={"DEAD_LETTER_SMOKE_UV_CACHE_DIR": "   "})
    assert cache == tmp_path / "cache"
    assert concurrent_cache == tmp_path / "concurrent-cache"


def test_main_passes_shared_cache_while_keeping_fresh_data_dirs(monkeypatch, tmp_path):
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    (plugin / "marker.txt").write_text("ok", encoding="utf-8")
    shared = tmp_path / "shared-uv-cache"
    seen = {}

    def fake_check(plugin_dir, cache, data, concurrent_cache, concurrent_data):
        seen.update(
            plugin_dir=plugin_dir,
            cache=cache,
            data=data,
            concurrent_cache=concurrent_cache,
            concurrent_data=concurrent_data,
        )
        return {"ok": True}

    monkeypatch.setenv("DEAD_LETTER_SMOKE_UV_CACHE_DIR", str(shared))
    monkeypatch.setattr(smoke, "check", fake_check)
    assert smoke.main(["--plugin-dir", str(plugin)]) == 0
    assert seen["cache"] == shared
    assert seen["concurrent_cache"] == shared
    assert seen["data"] != seen["concurrent_data"]
    assert seen["data"].parent == seen["plugin_dir"].parent
    assert seen["concurrent_data"].parent == seen["plugin_dir"].parent
