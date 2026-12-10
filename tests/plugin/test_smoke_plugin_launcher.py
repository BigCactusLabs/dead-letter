"""Offline launcher expansion contracts; the CI smoke tests the actual runtime."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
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
# that inherits its stdio, the way uv supervises the real server.
FAKE_LAUNCHER = textwrap.dedent("""
    import argparse, json, os, signal, subprocess, sys, time

    TOOLS = %s

    def parent(policy, pid_dir, rest):
        child = subprocess.Popen([sys.executable, __file__, *rest])
        # Ground truth for tests: this parent's only descendant.
        with open(os.path.join(pid_dir, str(os.getpid())), "w") as handle:
            handle.write(str(child.pid))

        def on_term(signum, frame):
            # Forward like uv does; the main thread's wait() then returns.
            # Calling child.wait() here would deadlock on Popen's wait lock.
            if policy == "forward":
                child.terminate()
            else:
                os._exit(0)

        signal.signal(signal.SIGTERM, on_term)
        sys.exit(child.wait())

    def server(argv):
        parser = argparse.ArgumentParser()
        parser.add_argument("version")
        parser.add_argument("--junk-once")
        parser.add_argument("--rendezvous")
        parser.add_argument("--linger", action="store_true")
        args = parser.parse_args(argv)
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
            else:
                result = {"tools": [{"name": name} for name in TOOLS]}
            print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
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


def _recorded_descendants(pid_dir: Path, root_pid: int) -> set[int] | None:
    if os.name == "nt":
        return None
    record = pid_dir / str(root_pid)
    deadline = time.monotonic() + 5
    while not record.exists() or not record.read_text():
        assert time.monotonic() < deadline, f"fake launcher {root_pid} recorded no child"
        time.sleep(0.01)
    return {int(record.read_text())}


@pytest.fixture
def process_tree(monkeypatch, pid_dir):
    """Real processes, but descendants come from the fake launcher's own record.

    Some sandboxes (macOS Seatbelt) refuse to exec the setuid `ps`; the real
    `ps` path is covered by test_descendant_pids_sees_a_real_grandchild.
    """
    monkeypatch.setattr(smoke, "_descendant_pids", lambda root_pid: _recorded_descendants(pid_dir, root_pid))


def _ps_blocked() -> bool:
    try:
        subprocess.run(["ps", "-p", str(os.getpid())], capture_output=True, timeout=10)
    except PermissionError:
        return True
    return False


def _raw_client(tmp_path, lines: list[str], strict: bool):
    script = tmp_path / "replier.py"
    script.write_text(textwrap.dedent(f"""
        import json, sys
        for line in {lines!r}:
            print(line, flush=True)
        request = json.loads(sys.stdin.readline())
        print(json.dumps({{"jsonrpc": "2.0", "id": request["id"], "result": {{"ok": True}}}}), flush=True)
    """))
    process = subprocess.Popen([sys.executable, str(script)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               text=True, encoding="utf-8")
    return process, smoke.StdioClient(process, strict_stdout=strict)


@pytest.mark.parametrize("lines, message", [
    (["Resolved 12 packages in 3ms"], "non-JSON line"),
    (["[1, 2]"], "non-object JSON"),
    (["x" * 500], "non-JSON line"),
])
def test_strict_stdout_rejects_stray_lines_before_the_reply(tmp_path, lines, message):
    process, client = _raw_client(tmp_path, lines, strict=True)
    try:
        with pytest.raises(RuntimeError, match=message) as error:
            client.request("ping")
        assert len(str(error.value)) < 300
    finally:
        process.stdin.close()
        process.wait(timeout=10)


def test_default_stdout_still_skips_stray_lines(tmp_path):
    process, client = _raw_client(tmp_path, ["Resolved 12 packages in 3ms", ""], strict=False)
    try:
        assert client.request("ping") == {"ok": True}
    finally:
        process.stdin.close()
        process.wait(timeout=10)


PS_OUTPUT = """\
    1     0
  100     1
  200   100
  300   200
  301   200
  400     1
  500   400
garbage line
  600   300
"""


def test_parse_descendants_walks_every_level_and_excludes_unrelated():
    assert smoke._parse_descendants(100, PS_OUTPUT) == {200, 300, 301, 600}
    assert smoke._parse_descendants(300, PS_OUTPUT) == {600}
    assert smoke._parse_descendants(600, PS_OUTPUT) == set()
    assert smoke._parse_descendants(999, PS_OUTPUT) == set()


@POSIX_ONLY
def test_descendant_pids_runs_ps(monkeypatch):
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, PS_OUTPUT, "")

    monkeypatch.setattr(smoke.subprocess, "run", fake_run)
    assert smoke._descendant_pids(200) == {300, 301, 600}
    assert calls == [["ps", "-eo", "pid=,ppid="]]


@POSIX_ONLY
@pytest.mark.parametrize("outcome", [FileNotFoundError("ps"), subprocess.CompletedProcess([], 1, "", "denied")])
def test_descendant_pids_fails_loudly_when_ps_fails_on_posix(monkeypatch, outcome):
    def fake_run(command, **kwargs):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(smoke.subprocess, "run", fake_run)
    with pytest.raises(smoke.SmokeFailure, match="ps"):
        smoke._descendant_pids(1)


def test_process_tree_checks_are_skipped_only_on_windows(monkeypatch):
    monkeypatch.setattr(smoke.os, "name", "nt")
    assert smoke._descendant_pids(1) is None
    assert smoke._wait_pids_gone({1, 2}, 0.1) == set()


@POSIX_ONLY
def test_descendant_pids_sees_a_real_grandchild(fake_launcher, pid_dir):
    if _ps_blocked():
        pytest.skip("this sandbox refuses to exec ps; CI runs this check")
    process = subprocess.Popen(fake_launcher(PIN), stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        client = smoke.StdioClient(process, strict_stdout=True)
        client.request("initialize")
        assert smoke._descendant_pids(process.pid) == _recorded_descendants(pid_dir, process.pid)
    finally:
        process.stdin.close()
        process.wait(timeout=10)


@POSIX_ONLY
def test_wait_pids_gone_reports_only_survivors():
    exited = subprocess.Popen([sys.executable, "-c", "pass"])
    exited.wait(timeout=10)
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert smoke._wait_pids_gone({exited.pid}, 2) == set()
        started = time.monotonic()
        assert smoke._wait_pids_gone({exited.pid, sleeper.pid}, 0.3) == {sleeper.pid}
        assert time.monotonic() - started < 5
    finally:
        sleeper.kill()
        sleeper.wait(timeout=10)
    assert smoke._wait_pids_gone({sleeper.pid}, 2) == set()


@POSIX_ONLY
@pytest.mark.parametrize("error, alive", [(PermissionError, True), (ProcessLookupError, False)])
def test_wait_pids_gone_treats_permission_error_as_alive(monkeypatch, error, alive):
    def fake_kill(pid, sig):
        raise error

    monkeypatch.setattr(smoke.os, "kill", fake_kill)
    assert smoke._wait_pids_gone({4242}, 0.1) == ({4242} if alive else set())


@POSIX_ONLY
def test_normal_close_passes_and_counts_the_supervised_server(process_tree, fake_launcher, tmp_path):
    result = smoke.launch(fake_launcher(PIN), dict(os.environ), tmp_path, PIN, timeout_s=5)
    assert result["version"] == PIN
    assert result["tools"] == smoke.PUBLISHED_TOOLS
    assert result["descendants"] == 1


def test_launch_rejects_wrong_server_version(process_tree, fake_launcher, tmp_path):
    with pytest.raises(smoke.SmokeFailure, match="does not match plugin pin"):
        smoke.launch(fake_launcher("0.0.1"), dict(os.environ), tmp_path, PIN, timeout_s=5)


@POSIX_ONLY
def test_sigterm_teardown_passes_when_parent_stops_its_child(process_tree, fake_launcher, tmp_path):
    result = smoke.launch(fake_launcher(PIN, "--linger"), dict(os.environ), tmp_path, PIN,
                          timeout_s=5, sigterm=True)
    assert result["descendants"] == 1


@POSIX_ONLY
def test_sigterm_teardown_catches_and_kills_an_orphaned_child(process_tree, fake_launcher, tmp_path):
    process = subprocess.Popen(fake_launcher(PIN, "--linger", policy="abandon"),
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        smoke.StdioClient(process, strict_stdout=True).request("initialize")
        descendants = smoke._descendant_pids(process.pid)
        assert len(descendants) == 1
        with pytest.raises(smoke.SmokeFailure, match="still alive"):
            smoke.terminate_tree(process, descendants, timeout_s=1)
        # The check kills what it caught so a failed smoke leaves nothing behind.
        assert smoke._wait_pids_gone(descendants, 5) == set()
    finally:
        smoke._cleanup(process, descendants)


@POSIX_ONLY
def test_sigterm_launch_requires_an_observed_child(monkeypatch, fake_launcher, tmp_path):
    monkeypatch.setattr(smoke, "_descendant_pids", lambda pid: set())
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
