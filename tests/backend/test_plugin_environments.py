"""Removal of the Claude plugin's environments from earlier plugin versions."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from dead_letter.backend import _plugin_environments as environments

SOURCE_ROOT = Path(environments.__file__).resolve().parents[2]
DAY = 24 * 60 * 60
SCRIPTS = "Scripts" if os.name == "nt" else "bin"
PYTHON = "python.exe" if os.name == "nt" else "python"
CONSOLE_SCRIPT = "dead-letter-mcp.exe" if os.name == "nt" else "dead-letter-mcp"


def age(environment: Path, seconds: float) -> None:
    then = time.time() - seconds
    os.utime(environment / "pyvenv.cfg", (then, then))


def make_environment(path: Path, *, seconds_old: float = 2 * DAY) -> Path:
    (path / SCRIPTS).mkdir(parents=True)
    (path / SCRIPTS / CONSOLE_SCRIPT).write_text("marker", encoding="utf-8")
    (path / "pyvenv.cfg").write_text("version_info = 3.12.0\n", encoding="utf-8")
    age(path, seconds_old)
    return path


@pytest.fixture
def data(tmp_path: Path) -> Path:
    directory = tmp_path / "plugins" / "data" / "demo-plugin"
    directory.mkdir(parents=True)
    return directory


@pytest.fixture
def running(data: Path) -> Path:
    return make_environment(data / "venv-0.4.17")


def nothing_in_use(_parent: Path, _names: list[str]) -> set[str]:
    return set()


def prune(running: Path, configured: str | None = None, in_use: environments.InUseCheck = nothing_in_use) -> None:
    environments.prune_stale_environments(str(running), configured or str(running), in_use=in_use)


def names(directory: Path) -> set[str]:
    return {entry.name for entry in directory.iterdir()}


# --- Sibling table ---


def test_lower_old_unused_environments_are_removed(data: Path, running: Path, capfd: pytest.CaptureFixture[str]) -> None:
    for version in ("0.0.1", "0.4.9", "0.4.16"):
        make_environment(data / f"venv-{version}")

    prune(running)

    assert names(data) == {"venv-0.4.17"}
    assert (running / "pyvenv.cfg").is_file()
    out, err = capfd.readouterr()
    assert out == ""
    assert err.splitlines() == [
        f"dead-letter-mcp: removed old environment venv-{version}" for version in ("0.0.1", "0.4.16", "0.4.9")
    ]


@pytest.mark.parametrize("name", [
    "venv-0.4.18", "venv-0.4.100", "venv-0.10.0", "venv-1.0.0",  # higher
    "venv-0.4.017",  # equal
    "venv-0.4.16rc1", "venv-0.4", "venv-0.4.16.bak", "venv-0.4.16.1", "venv-", "venv", "xvenv-0.4.16",
    "venv-0.4.16.removing-", "venv-0.4.16.removing-12x", "venv-0.4.16rc1.removing-12", "venv-0.4.-1",
    "venv-0.4.١٦",
])
def test_other_names_and_versions_are_untouched(data: Path, running: Path, name: str) -> None:
    sibling = make_environment(data / name)
    prune(running)
    assert (sibling / SCRIPTS / CONSOLE_SCRIPT).is_file()


def test_file_with_an_environment_name_is_untouched(data: Path, running: Path) -> None:
    (data / "venv-0.0.1").write_text("keep", encoding="utf-8")
    (data / "venv-0.0.1.removing-7").write_text("keep", encoding="utf-8")
    prune(running)
    assert names(data) == {"venv-0.4.17", "venv-0.0.1", "venv-0.0.1.removing-7"}


def link_directory(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        # Creating a junction, unlike a symlink, needs no Windows privilege.
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, stdout=subprocess.DEVNULL)


def test_links_are_untouched_and_never_followed(tmp_path: Path, data: Path, running: Path) -> None:
    outside = make_environment(tmp_path / "outside" / "venv-0.0.1")
    link_directory(data / "venv-0.0.1", outside)
    link_directory(data / "venv-0.0.2.removing-7", outside)
    inside = make_environment(data / "venv-0.0.3")
    link_directory(inside / "linked", outside)
    leftover = make_environment(data / "venv-0.0.4.removing-7")
    link_directory(leftover / "linked", outside)

    prune(running)

    assert names(data) == {"venv-0.4.17", "venv-0.0.1", "venv-0.0.2.removing-7"}
    assert (outside / "pyvenv.cfg").is_file()
    assert (outside / SCRIPTS / CONSOLE_SCRIPT).is_file()


@pytest.mark.parametrize("missing", ["pyvenv.cfg", f"{SCRIPTS}/{CONSOLE_SCRIPT}"])
def test_directory_without_the_environment_files_is_untouched(data: Path, running: Path, missing: str) -> None:
    sibling = make_environment(data / "venv-0.0.1")
    (sibling / missing).unlink()
    prune(running)
    assert sibling.is_dir()


@pytest.mark.parametrize("seconds_old", [0, DAY - 600, -DAY])
def test_recently_built_environment_is_untouched(data: Path, running: Path, seconds_old: float) -> None:
    sibling = make_environment(data / "venv-0.0.1", seconds_old=seconds_old)
    prune(running)
    assert (sibling / "pyvenv.cfg").is_file()


def test_environment_in_use_is_untouched(data: Path, running: Path) -> None:
    make_environment(data / "venv-0.0.1")
    make_environment(data / "venv-0.0.2")
    prune(running, in_use=lambda _parent, _names: {"venv-0.0.1"})
    assert names(data) == {"venv-0.0.1", "venv-0.4.17"}


def test_failing_in_use_check_removes_nothing(data: Path, running: Path, capfd: pytest.CaptureFixture[str]) -> None:
    make_environment(data / "venv-0.0.1")
    make_environment(data / "venv-0.0.2.removing-7")

    def fail(_parent: Path, _names: list[str]) -> set[str]:
        raise subprocess.TimeoutExpired("ps", 10)

    prune(running, in_use=fail)

    assert names(data) == {"venv-0.0.1", "venv-0.0.2.removing-7", "venv-0.4.17"}
    out, err = capfd.readouterr()
    assert out == ""
    assert err == "dead-letter-mcp: kept old environments, in-use check failed: TimeoutExpired\n"


def test_in_use_check_runs_once_and_only_for_candidates(data: Path, running: Path) -> None:
    calls: list[list[str]] = []

    def record(_parent: Path, names: list[str]) -> set[str]:
        calls.append(names)
        return set(names)

    make_environment(data / "venv-0.0.1", seconds_old=0)
    make_environment(data / "venv-9.0.0")
    prune(running, in_use=record)
    assert calls == []

    make_environment(data / "venv-0.0.2")
    make_environment(data / "venv-0.0.3")
    prune(running, in_use=record)
    assert calls == [["venv-0.0.2", "venv-0.0.3"]]


def test_leftover_of_an_interrupted_removal_is_deleted(data: Path, running: Path) -> None:
    leftover = data / "venv-0.0.1.removing-4321"
    leftover.mkdir()
    (leftover / "partial").write_text("x", encoding="utf-8")
    prune(running)
    assert names(data) == {"venv-0.4.17"}


def test_environment_is_renamed_before_deletion_and_a_failure_is_reported_once(
    data: Path, running: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    make_environment(data / "venv-0.0.1")
    make_environment(data / "venv-0.0.2.removing-7")

    def refuse(path: Path, *, onexc: object) -> None:
        assert callable(onexc)
        onexc(os.unlink, str(path), PermissionError())
        onexc(os.rmdir, str(path), OSError())

    monkeypatch.setattr(environments.shutil, "rmtree", refuse)
    prune(running)

    assert names(data) == {"venv-0.4.17", f"venv-0.0.1.removing-{os.getpid()}", "venv-0.0.2.removing-7"}
    assert capfd.readouterr().err == (
        "dead-letter-mcp: could not fully remove old environment venv-0.0.1: PermissionError\n"
    )


def test_failed_rename_leaves_the_environment_complete(
    data: Path, running: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sibling = make_environment(data / "venv-0.0.1")

    def refuse(_self: Path, _target: Path) -> Path:
        raise PermissionError

    monkeypatch.setattr(Path, "rename", refuse)
    prune(running)
    assert names(data) == {"venv-0.0.1", "venv-0.4.17"}
    assert (sibling / SCRIPTS / CONSOLE_SCRIPT).is_file()


def test_environment_taken_by_another_server_is_not_reported(
    data: Path, running: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    make_environment(data / "venv-0.0.1")

    def other_server_removes_it(parent: Path, names: list[str]) -> set[str]:
        for name in names:
            shutil.rmtree(parent / name)
        return set()

    prune(running, in_use=other_server_removes_it)
    assert names(data) == {"venv-0.4.17"}
    assert capfd.readouterr() == ("", "")


# --- Activation ---


def assert_no_op(running: Path, configured: str | None) -> None:
    sibling = make_environment(running.parent / "venv-0.0.1")
    leftover = make_environment(running.parent / "venv-0.0.2.removing-7")
    environments.prune_stale_environments(str(running), configured, in_use=nothing_in_use)
    assert (sibling / SCRIPTS / CONSOLE_SCRIPT).is_file()
    assert (leftover / SCRIPTS / CONSOLE_SCRIPT).is_file()


@pytest.mark.parametrize("parent", ["plugins/cache/demo", "other/data/demo", "plugins/data", "plugins/data/demo/nested"])
def test_no_op_outside_the_plugin_data_layout(tmp_path: Path, parent: str) -> None:
    running = make_environment(tmp_path / parent / "venv-0.4.17")
    assert_no_op(running, str(running))


@pytest.mark.parametrize("name", ["venv-0.4.17rc1", "venv-0.4", "venv", ".venv", "venv-0.4.17.removing-7"])
def test_no_op_when_the_running_environment_has_another_name(data: Path, name: str) -> None:
    running = make_environment(data / name)
    assert_no_op(running, str(running))


@pytest.mark.parametrize("configured", [None, "", "other", "missing"])
def test_no_op_without_a_matching_uv_project_environment(
    tmp_path: Path, running: Path, configured: str | None
) -> None:
    make_environment(tmp_path / "other")
    assert_no_op(running, str(tmp_path / configured) if configured else configured)


@pytest.mark.parametrize("missing", ["pyvenv.cfg", f"{SCRIPTS}/{CONSOLE_SCRIPT}"])
def test_no_op_when_the_running_environment_is_incomplete(running: Path, missing: str) -> None:
    (running / missing).unlink()
    assert_no_op(running, str(running))


def test_no_op_when_the_running_environment_is_a_link(tmp_path: Path, data: Path) -> None:
    target = make_environment(tmp_path / "elsewhere")
    link_directory(data / "venv-0.4.17", target)
    assert_no_op(data / "venv-0.4.17", str(data / "venv-0.4.17"))


def test_no_op_when_the_data_directory_is_a_link(tmp_path: Path) -> None:
    make_environment(tmp_path / "elsewhere" / "venv-0.4.17")
    (tmp_path / "plugins" / "data").mkdir(parents=True)
    link_directory(tmp_path / "plugins" / "data" / "demo", tmp_path / "elsewhere")
    running = tmp_path / "plugins" / "data" / "demo" / "venv-0.4.17"
    assert_no_op(running, str(running))


# --- In-use checks ---


def fake_ps(monkeypatch: pytest.MonkeyPatch, result: str | Exception) -> None:
    def run(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        assert options["stdin"] == subprocess.DEVNULL, "ps must not read the MCP channel"
        if isinstance(result, Exception):
            raise result
        return subprocess.CompletedProcess(command, 0, result, None)

    monkeypatch.setattr(environments.subprocess, "run", run)


def test_posix_check_matches_the_data_directory_and_whole_name(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_ps(monkeypatch, (
        f"    1 /sbin/init\n{os.getpid():>5} python -m pytest\n"
        "  77 /c/plugins/data/demo/venv-0.0.1/bin/python /c/plugins/data/demo/venv-0.0.1/bin/dead-letter-mcp\n"
        "  78 /c/plugins/data/elsewhere/venv-0.0.2/bin/python\n"
        "  79 /c/plugins/data/demo/venv-0.0.30/bin/python\n"
    ))
    found = environments._posix_in_use(Path("/c/plugins/data/demo"), ["venv-0.0.1", "venv-0.0.2", "venv-0.0.3"])
    assert found == {"venv-0.0.1"}


@pytest.mark.parametrize("result", [
    FileNotFoundError("ps"),
    subprocess.CalledProcessError(1, "ps"),
    subprocess.TimeoutExpired("ps", 10),
    "",
    "usage: ps [-A]\n",
    "    1 /sbin/init\n",
    f"{os.getpid()}\n    1 /sbin/init\n",
], ids=["missing", "non-zero", "timeout", "empty", "usage", "own-process-absent", "no-arguments"])
def test_posix_check_raises_when_ps_is_unusable(monkeypatch: pytest.MonkeyPatch, result: str | Exception) -> None:
    fake_ps(monkeypatch, result)
    with pytest.raises((OSError, subprocess.SubprocessError, ValueError)):
        environments._posix_in_use(Path("/c/plugins/data/demo"), ["venv-0.0.1"])


@pytest.mark.parametrize("name", [
    "d\u00e9mo", "de\tmo",
    pytest.param("de\\mo", marks=pytest.mark.skipif(os.name == "nt", reason="a backslash separates paths")),
])
def test_posix_check_raises_when_ps_could_rewrite_the_directory_name(name: str) -> None:
    with pytest.raises(ValueError):
        environments._posix_in_use(Path("/c/plugins/data") / name, ["venv-0.0.1"])


@pytest.mark.skipif(os.name == "nt", reason="Windows has no ps")
def test_posix_check_sees_the_end_of_a_long_command_line() -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", "print('ready', flush=True); input()", "x" * 20_000, "/demo/venv-0.0.1/bin/end"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )
    try:
        assert process.stdout is not None and process.stdout.readline().strip() == b"ready"
        found = environments._posix_in_use(Path("/c/plugins/data/demo"), ["venv-0.0.1", "venv-0.0.2"])
        assert found == {"venv-0.0.1"}
    finally:
        process.communicate(b"\n", timeout=30)


def test_windows_check_opens_executables_without_changing_them(tmp_path: Path) -> None:
    for name in ("venv-0.0.1", "venv-0.0.2", "venv-0.0.3"):
        (tmp_path / name / "Scripts").mkdir(parents=True)
        for executable in ("python.exe", "dead-letter-mcp.exe"):
            (tmp_path / name / "Scripts" / executable).write_bytes(b"MZ")
    free = tmp_path / "venv-0.0.1" / "Scripts" / "python.exe"
    before = free.stat().st_mtime_ns
    # A directory cannot be opened for writing on any OS, unlike a locked file.
    refused = tmp_path / "venv-0.0.2" / "Scripts" / "python.exe"
    refused.unlink()
    refused.mkdir()
    (tmp_path / "venv-0.0.3" / "Scripts" / "dead-letter-mcp.exe").unlink()

    found = environments._windows_in_use(tmp_path, ["venv-0.0.1", "venv-0.0.2", "venv-0.0.3"])

    assert found == {"venv-0.0.2", "venv-0.0.3"}
    assert (free.read_bytes(), free.stat().st_mtime_ns) == (b"MZ", before)


# --- Real environments and the real server ---


def test_real_environment_survives_while_its_python_runs(data: Path) -> None:
    old, new = data / "venv-0.0.1", data / "venv-0.0.2"
    for environment in (old, new):
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(environment)], check=True)
        # Runs as a script, like the console script of a plugin session.
        (environment / SCRIPTS / CONSOLE_SCRIPT).write_text(
            "import time\nprint('ready', flush=True)\ntime.sleep(600)\n", encoding="utf-8"
        )
    age(old, 2 * DAY)

    def prune_from_new() -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "UV_PROJECT_ENVIRONMENT": str(new), "PYTHONPATH": str(SOURCE_ROOT)}
        code = "from dead_letter.backend import _plugin_environments as e; e._run()"
        return subprocess.run(
            [str(new / SCRIPTS / PYTHON), "-c", code], env=env, capture_output=True, encoding="utf-8", check=True,
        )

    process = subprocess.Popen(
        [str(old / SCRIPTS / PYTHON), str(old / SCRIPTS / CONSOLE_SCRIPT)], stdout=subprocess.PIPE
    )
    try:
        assert process.stdout is not None and process.stdout.readline().strip() == b"ready"
        first = prune_from_new()
        assert (first.stdout, first.stderr) == ("", "")
        assert names(data) == {"venv-0.0.1", "venv-0.0.2"}
        assert (old / "pyvenv.cfg").is_file()
    finally:
        process.kill()
        process.communicate(timeout=30)

    if os.name == "nt":
        deadline = time.monotonic() + 30
        while environments._windows_in_use(data, [old.name]) and time.monotonic() < deadline:
            time.sleep(0.1)
    second = prune_from_new()
    assert (second.stdout, second.stderr) == ("", "dead-letter-mcp: removed old environment venv-0.0.1\n")
    assert names(data) == {"venv-0.0.2"}


@pytest.mark.parametrize("sabotage", [
    "e.prune_stale_environments = fail",
    "e.threading = type('T', (), {'Thread': fail})",
], ids=["prune-raises", "thread-does-not-start"])
def test_server_starts_when_the_cleanup_raises(sabotage: str) -> None:
    code = (
        "from dead_letter.backend import _plugin_environments as e, mcp_server\n"
        "def fail(*args, **kwargs):\n    raise RuntimeError('private detail')\n"
        f"{sabotage}\nmcp_server.main()\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
    )
    request = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"},
    }}
    try:
        assert process.stdin is not None and process.stdout is not None
        process.stdin.write(json.dumps(request) + "\n")
        process.stdin.flush()
        response = json.loads(process.stdout.readline())
        rest, err = process.communicate(timeout=60)
    finally:
        process.kill()
        process.wait(timeout=30)
    assert response["id"] == 1 and response["result"]["serverInfo"]["name"] == "dead-letter"
    assert rest == ""
    assert process.returncode == 0
    assert [line for line in err.splitlines() if "environment" in line] in (
        ["dead-letter-mcp: old environment cleanup failed: RuntimeError"],
        ["dead-letter-mcp: old environment cleanup did not start: RuntimeError"],
    )
    assert "private detail" not in err
