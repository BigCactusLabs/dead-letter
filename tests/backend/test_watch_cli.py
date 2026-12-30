"""``dead-letter watch``: argument checks, conversion modes, events and exit codes.

Most tests run the real CLI, manager and converter in process and replace only
the OS event source: a script yields the arrivals and then raises a signal.
The last section runs the command in a subprocess with the polling watcher.
"""

from __future__ import annotations

import asyncio
import builtins
import errno
import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from watchfiles import Change

from dead_letter.backend import cli, watch, watch_cli
from dead_letter.backend.watch import WatchManager
from dead_letter.core import _pipeline
from dead_letter.core.types import ConvertOptions

from .helpers import UNKNOWN_USER, make_home_indeterminate

SECRET = "SYNTHETIC-PRIVATE-TEXT"
Script = Callable[["Session"], AsyncIterator[list[Path]]]


def _eml(subject: str, body: str = "Hello") -> bytes:
    return f"From: a@example.com\nTo: b@example.com\nSubject: {subject}\n\n{body}\n".encode()


ATTACHMENT_EML = (
    b"From: a@example.com\nSubject: With file\nMIME-Version: 1.0\nContent-Type: multipart/mixed; boundary=B\n\n"
    b"--B\nContent-Type: text/plain\n\nSee attached\n"
    b"--B\nContent-Type: text/plain\nContent-Disposition: attachment; filename=note.txt\n\nattached\n--B--\n"
)


@dataclass
class Session:
    """What a script sees of the running watch."""

    root: Path
    watch_filter: Callable[[Change, str], bool]
    handled: list[str]
    refused: list[Path] = field(default_factory=list)

    async def wait(self, count: int) -> None:
        """Wait until ``count`` files have been handed to the converter and finished."""
        async with asyncio.timeout(10):
            while len(self.handled) < count:
                await asyncio.sleep(0.005)

    async def settle(self) -> None:
        """Give an unwanted conversion time to happen."""
        await asyncio.sleep(0.1)


@dataclass
class Run:
    code: int
    out: str
    err: str
    handled: list[str]

    @property
    def events(self) -> list[dict[str, Any]]:
        # NDJSON: every line is one complete object.
        return [json.loads(line) for line in self.out.splitlines()]

    def named(self, name: str) -> list[dict[str, Any]]:
        return [event for event in self.events if event["event"] == name]


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path.resolve()
    (root / "in" / "sub" / "deep").mkdir(parents=True)
    monkeypatch.chdir(root)
    return root


@pytest.fixture
def run_watch(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """Run ``dead-letter watch`` with scripted events, then stop it with a signal."""
    handled: list[str] = []
    real_manager = watch.WatchManager
    real_process = watch_cli._CliWatchProcessor.process_admitted_file

    def fast_manager(**kwargs: Any) -> watch.WatchManager:
        # The dedupe window must be the one the CLI chose.
        assert kwargs["dedupe_window_seconds"] is None
        return real_manager(stable_poll_interval=0.002, **kwargs)

    async def process_admitted_file(self: Any, path: Path, options: ConvertOptions, **kwargs: Any) -> object:
        try:
            return await real_process(self, path, options, **kwargs)
        finally:
            handled.append(path.name)

    monkeypatch.setattr(watch, "WatchManager", fast_manager)
    monkeypatch.setattr(watch_cli._CliWatchProcessor, "process_admitted_file", process_admitted_file)

    def run(*argv: str, script: Script | None = None, stop: int | None = signal.SIGINT) -> Run:
        timed_out: list[TimeoutError] = []

        async def fake_awatch(directory: Path, **kwargs: Any):
            try:
                async for changes in scripted_changes(directory, **kwargs):
                    yield changes
            except TimeoutError as exc:
                # The watch reports this as a watcher failure, which a test may expect.
                timed_out.append(exc)
                raise

        async def scripted_changes(
            directory: Path, *, watch_filter: Any, stop_event: asyncio.Event, **_kwargs: Any,
        ) -> AsyncIterator[set[tuple[Change, str]]]:
            session = Session(directory, watch_filter, handled)
            if script is not None:
                async for paths in script(session):
                    changes = {(Change.added, str(path)) for path in paths}
                    session.refused += [Path(path) for change, path in changes if not watch_filter(change, path)]
                    if accepted := {change for change in changes if watch_filter(*change)}:
                        yield accepted
            if stop is not None:
                signal.raise_signal(stop)
            async with asyncio.timeout(10):
                await stop_event.wait()

        handled.clear()
        monkeypatch.setattr(watch, "awatch", fake_awatch)
        capsys.readouterr()
        code = cli.main(["watch", *argv])
        captured = capsys.readouterr()
        assert not timed_out, "the script or the end of the watch took too long"
        return Run(code, captured.out, captured.err, list(handled))

    return run


def existing(count: int) -> Script:
    """A script that only waits for the files present at startup."""
    async def script(session: Session) -> AsyncIterator[list[Path]]:
        await session.wait(count)
        await session.settle()
        for nothing in ():
            yield nothing
    return script


def _files(root: Path) -> list[str]:
    return sorted(path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file())


@pytest.fixture
def no_session(monkeypatch: pytest.MonkeyPatch) -> None:
    def start(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the watch started before its arguments were checked")

    monkeypatch.setattr(watch.WatchManager, "start", start)


def _json_error(capsys: pytest.CaptureFixture[str]) -> dict[str, str]:
    captured = capsys.readouterr()
    assert captured.out == ""
    (line,) = captured.err.splitlines()
    error = json.loads(line)
    assert error["stage"] == "watch"
    return error


# --- arguments and dispatch ---------------------------------------------------


def test_help_lists_the_watch_options(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        cli.main(["watch", "--help"])
    assert caught.value.code == 0
    text = capsys.readouterr().out
    for flag in ("--output", "--bundle", "--source-handling", "--no-existing", "--dry-run", "--delete-eml", "--json",
                 "--preset", "--no-strip-hidden-text", "--thread-mode"):
        assert flag in text
    # Options of other inputs are not offered.
    for flag in ("--stdout", "--report", "--mbox-resume"):
        assert flag not in text


def test_top_level_help_lists_watch(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    assert "watch" in capsys.readouterr().out


def test_bare_watch_is_the_subcommand_even_beside_a_watch_directory(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    (workdir / "watch").mkdir()
    (workdir / "watch" / "a.eml").write_bytes(_eml("Inside"))
    seen: list[str] = []

    def run_watch(args: Any, *, options: ConvertOptions) -> int:
        seen.append(args.input_dir)
        return 7

    monkeypatch.setattr(watch_cli, "run_watch", run_watch)
    assert cli.main(["watch", "in", "--output", "out"]) == 7
    assert seen == ["in"]
    with pytest.raises(SystemExit) as caught:
        cli.main(["watch"])
    assert caught.value.code == 2
    assert "input_dir" in capsys.readouterr().err
    # A folder of that name still converts through a path or the explicit command.
    assert cli.main(["./watch", "--output", "implicit"]) == 0
    assert cli.main(["convert", "watch", "--output", "explicit"]) == 0
    assert seen == ["in"]
    assert _files(workdir / "implicit") == _files(workdir / "explicit") == ["inside.md"]


@pytest.mark.usefixtures("no_session")
@pytest.mark.parametrize(("argv", "message"), [
    (["in"], "--output"),
    (["--output", "out"], "input_dir"),
    (["in", "--output", "out", "--delete-eml", "--bundle"], "--delete-eml cannot be used with --bundle"),
    (["in", "--output", "out", "--source-handling", "copy"], "--source-handling requires --bundle"),
    (["in", "--output", "out", "--source-handling", "move"], "--source-handling requires --bundle"),
    (["in", "--output", "out", "--bundle", "--source-handling", "delete"], "invalid choice"),
    (["in", "--output", "out", "--preset", "nope"], "invalid choice"),
    (["in", "--outp", "out"], "--output"),
    (["in", "--output", "out", "--bun"], "--bun"),
    (["in", "--output", "out", "--no-exist"], "--no-exist"),
    (["in", "--output", "out", "--report"], "--report"),
    (["in", "--output", "out", "--stdout"], "--stdout"),
    (["in", "other", "--output", "out"], "other"),
])
@pytest.mark.parametrize("extra", [[], ["--json"]])
def test_usage_errors_exit_2_and_create_nothing(
    workdir: Path, capsys: pytest.CaptureFixture[str], argv: list[str], message: str, extra: list[str],
) -> None:
    try:
        code: object = cli.main(["watch", *argv, *extra])
    except SystemExit as exc:
        code = exc.code
    assert code == 2
    captured = capsys.readouterr()
    assert message in captured.err
    assert captured.out == ""
    assert not (workdir / "out").exists()


# --- the optional dependency --------------------------------------------------


@pytest.mark.usefixtures("no_session")
def test_missing_watchfiles_is_reported_with_the_extra(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setitem(sys.modules, "watchfiles", None)
    assert cli.main(["watch", "in", "--output", "out"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "watch: watch_dependency_missing: dead-letter watch requires watchfiles; "
        "install with: pip install 'dead-letter[cli]'\n"
    )
    assert cli.main(["watch", "in", "--output", "out", "--json"]) == 1
    assert _json_error(capsys) == {
        "stage": "watch", "error_code": "watch_dependency_missing",
        "hint": "Install watch support with: pip install 'dead-letter[cli]'.",
    }
    assert not (workdir / "out").exists()


@pytest.mark.usefixtures("no_session")
@pytest.mark.parametrize(("error", "detail"), [
    (ModuleNotFoundError("No module named 'sniffio'", name="sniffio"), "missing sniffio"),
    (ImportError("incompatible binary"), "incompatible binary"),
])
def test_broken_watchfiles_is_reported_as_a_broken_install(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], error: ImportError, detail: str,
) -> None:
    real_import = builtins.__import__

    def fail_watchfiles(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "watchfiles":
            raise error
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fail_watchfiles)
    text_code = cli.main(["watch", "in", "--output", "out"])
    text = capsys.readouterr().err
    json_code = cli.main(["watch", "in", "--output", "out", "--json"])
    monkeypatch.undo()
    assert (text_code, json_code) == (1, 1)
    assert text == f"watch: watch_dependency_missing: watchfiles failed to import: {detail}\n"
    assert _json_error(capsys)["error_code"] == "watch_dependency_missing"


def test_other_commands_do_not_import_watchfiles(workdir: Path) -> None:
    (workdir / "a.eml").write_bytes(_eml("Plain"))
    code = (
        "import sys; from dead_letter.backend import cli; "
        "rc = cli.main(['convert', 'a.eml', '--output', 'out']); "
        "sys.exit(rc or ('watchfiles' in sys.modules) * 9)"
    )
    completed = subprocess.run([sys.executable, "-c", code], cwd=workdir, capture_output=True, timeout=60, check=False)
    assert completed.returncode == 0, completed.stderr


# --- directories --------------------------------------------------------------


@pytest.mark.usefixtures("no_session")
@pytest.mark.parametrize(("argv", "code"), [
    (["missing", "--output", "out"], "input_unusable"),
    (["in/note.eml", "--output", "out"], "input_unusable"),
    (["in", "--output", "in/note.eml"], "output_unusable"),
    (["in", "--output", "in/note.eml/out"], "output_unusable"),
    (["in", "--output", "in"], "output_overlap"),
    (["in", "--output", "./in/sub/.."], "output_overlap"),
    (["in", "--output", "."], "output_overlap"),
    (["in/sub", "--output", "in"], "output_overlap"),
    ([f"{UNKNOWN_USER}/in", "--output", "out"], "invalid_path"),
    (["in", "--output", f"{UNKNOWN_USER}/out"], "invalid_path"),
])
@pytest.mark.parametrize("extra", [[], ["--bundle"], ["--dry-run"]])
def test_unusable_directories_exit_1_before_the_watch_starts(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    argv: list[str], code: str, extra: list[str],
) -> None:
    make_home_indeterminate(monkeypatch)
    (workdir / "in" / "note.eml").write_bytes(_eml("Note"))
    before = sorted(workdir.rglob("*"))

    assert cli.main(["watch", *argv, *extra]) == 1
    captured = capsys.readouterr()
    (line,) = captured.err.splitlines()
    assert line.startswith(f"watch: {code}: ")
    assert captured.out == ""

    assert cli.main(["watch", *argv, *extra, "--json"]) == 1
    error = _json_error(capsys)
    assert error["error_code"] == code
    # Fixed hints: a path may name a person or a client.
    assert str(workdir) not in error["hint"] and "note.eml" not in error["hint"]
    assert sorted(workdir.rglob("*")) == before


@pytest.mark.usefixtures("no_session")
def test_output_overlap_is_seen_through_a_symlink(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    try:
        (workdir / "alias").symlink_to(workdir / "in", target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"cannot create a symlink here: {exc}")
    assert cli.main(["watch", "in", "--output", "alias", "--json"]) == 1
    assert _json_error(capsys)["error_code"] == "output_overlap"
    assert cli.main(["watch", "alias", "--output", "in", "--json"]) == 1
    assert _json_error(capsys)["error_code"] == "output_overlap"


@pytest.mark.usefixtures("no_session")
def test_output_overlap_is_seen_without_inode_numbers(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    real_stat = Path.stat

    def no_inode(path: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        found = real_stat(path, *args, **kwargs)
        return os.stat_result([found.st_mode, 0, *list(found)[2:]])

    monkeypatch.setattr(Path, "stat", no_inode)
    before = sorted(workdir.rglob("*"))
    for source in ("in", "in/sub"):
        assert cli.main(["watch", source, "--output", "IN", "--json"]) == 1
        assert _json_error(capsys)["error_code"] == "output_overlap"
    assert sorted(workdir.rglob("*")) == before


@pytest.mark.parametrize("bundle", [False, True])
def test_nested_output_is_allowed_and_never_ingested(workdir: Path, run_watch, bundle: bool) -> None:
    source = workdir / "in" / "note.eml"
    source.write_bytes(_eml("Note"))
    stale = workdir / "in" / "out" / "stale.eml"
    stale.parent.mkdir()
    stale.write_bytes(_eml("Stale"))
    refused: list[Path] = []

    async def script(session: Session) -> AsyncIterator[list[Path]]:
        await session.wait(1)
        # Everything the conversion wrote, and mail already there, arrives as an event.
        yield [path for path in stale.parent.rglob("*") if path.is_file()]
        late = workdir / "in" / "late.eml"
        late.write_bytes(_eml("Late"))
        yield [late]
        await session.wait(2)
        await session.settle()
        refused.extend(session.refused)

    run = run_watch("in", "--output", "in/out", *["--bundle"] * bundle, "--json", script=script)

    assert run.code == 130
    assert run.handled == ["note.eml", "late.eml"]
    assert [event["source"] for event in run.named("converted")] == ["note.eml", "late.eml"]
    assert stale in refused
    if bundle:
        assert stale.parent / "note" / "note.eml" in refused
        assert (stale.parent / "note" / "note.eml").read_bytes() == source.read_bytes()
    else:
        assert _files(stale.parent) == ["late.md", "note.md", "stale.eml"]


# --- an output directory that changes while watching ----------------------------


@pytest.fixture(params=["dir_fd", "by-path"])
def output_access(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Run with open-directory output (POSIX) and with the by-path checks Windows uses."""
    if request.param == "by-path":
        monkeypatch.setattr(watch_cli, "_USE_DIR_FD", False)
    elif not watch_cli._USE_DIR_FD:
        pytest.skip("needs dir_fd support")
    return request.param


def _link(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"cannot create a symlink here: {exc}")


@pytest.mark.usefixtures("output_access")
@pytest.mark.parametrize("target", ["in", "outside", "missing", "another-directory"])
@pytest.mark.parametrize("extra", [
    [], ["--delete-eml"], ["--bundle"], ["--bundle", "--source-handling", "move"], ["--dry-run"],
])
def test_replaced_output_root_ends_the_watch_without_writing(
    workdir: Path, run_watch, extra: list[str], target: str,
) -> None:
    (workdir / "outside").mkdir()
    (workdir / "out").mkdir()
    (workdir / "in" / "one.eml").write_bytes(_eml("One"))
    second = workdir / "in" / "two.eml"

    async def script(session: Session) -> AsyncIterator[list[Path]]:
        await session.wait(1)
        (workdir / "out").rename(workdir / "approved")
        if target == "another-directory":
            (workdir / "out").mkdir()
        elif target != "missing":
            _link(workdir / "out", workdir / target)
        second.write_bytes(ATTACHMENT_EML)
        yield [second]

    # No signal: the watch has to end by itself.
    run = run_watch("in", "--output", "out", "--json", *extra, script=script, stop=None)

    assert run.code == 1
    assert [event["event"] for event in run.events] == ["started", "converted", "watch_error", "stopped"]
    assert (run.events[-1]["errors"], run.events[-1]["files_detected"]) == (1, 1)
    assert second.read_bytes() == ATTACHMENT_EML
    assert _files(workdir / "outside") == []
    assert [name for name in _files(workdir / "in") if not name.endswith(".eml")] == []
    if target != "missing":
        assert _files(workdir / "out") == (_files(workdir / "in") if target == "in" else [])


@pytest.mark.usefixtures("output_access")
@pytest.mark.parametrize("extra", [[], ["--delete-eml"], ["--bundle"], ["--bundle", "--source-handling", "move"]])
def test_output_replaced_during_a_conversion_aborts_fatally_without_writing(
    workdir: Path, run_watch, monkeypatch: pytest.MonkeyPatch, extra: list[str],
) -> None:
    (workdir / "outside").mkdir()
    source = workdir / "in" / "sub" / "mail.eml"
    source.write_bytes(ATTACHMENT_EML)
    real = _pipeline._build_rendered_markdown

    def replace_then_render(*args: Any, **kwargs: Any) -> Any:
        (workdir / "out").rename(workdir / "approved")
        _link(workdir / "out", workdir / "outside")
        return real(*args, **kwargs)

    monkeypatch.setattr(_pipeline, "_build_rendered_markdown", replace_then_render)
    run = run_watch("in", "--output", "out", "--json", *extra, script=existing(1), stop=None)

    assert run.code == 1
    assert [event["event"] for event in run.events] == ["started", "watch_error", "stopped"]
    assert _files(workdir / "outside") == []
    assert _files(workdir / "approved") == []
    assert source.read_bytes() == ATTACHMENT_EML


@pytest.mark.skipif(not watch_cli._USE_DIR_FD, reason="needs dir_fd support")
@pytest.mark.parametrize("extra", [[], ["--delete-eml"], ["--bundle"], ["--bundle", "--source-handling", "move"]])
def test_output_replaced_after_write_rolls_back_and_aborts_fatally(
    workdir: Path, run_watch, monkeypatch: pytest.MonkeyPatch, extra: list[str],
) -> None:
    (workdir / "outside").mkdir()
    source = workdir / "in" / "sub" / "mail.eml"
    source.write_bytes(ATTACHMENT_EML)
    swapped = False

    def swap_output() -> None:
        nonlocal swapped
        if not swapped:
            swapped = True
            (workdir / "out").rename(workdir / "approved")
            _link(workdir / "out", workdir / "outside")

    if "--bundle" in extra:
        real_serialize = _pipeline.serialize_markdown

        def serialize_and_swap(*args: Any, **kwargs: Any) -> str:
            text = real_serialize(*args, **kwargs)
            swap_output()
            return text

        monkeypatch.setattr(_pipeline, "serialize_markdown", serialize_and_swap)
    else:
        real_open_out = _pipeline._open_collision_safe_output

        def open_and_swap(*args: Any, **kwargs: Any) -> Any:
            result = real_open_out(*args, **kwargs)
            swap_output()
            return result

        monkeypatch.setattr(_pipeline, "_open_collision_safe_output", open_and_swap)

    run = run_watch("in", "--output", "out", "--json", *extra, script=existing(1), stop=None)

    assert swapped
    assert run.code == 1
    assert [event["event"] for event in run.events] == ["started", "watch_error", "stopped"]
    assert _files(workdir / "outside") == []
    assert _files(workdir / "approved") == []
    assert source.read_bytes() == ATTACHMENT_EML


@pytest.mark.skipif(not watch_cli._USE_DIR_FD, reason="needs dir_fd support")
def test_zero_inode_posix_output_stays_bound_to_startup_handle(
    workdir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = workdir / "out"
    out.mkdir()
    real_fstat = os.fstat
    real_lstat = os.lstat

    def zero_ino(st: os.stat_result) -> os.stat_result:
        vals = list(st)
        vals[1] = 0
        return os.stat_result(vals)

    monkeypatch.setattr(os, "fstat", lambda fd: zero_ino(real_fstat(fd)))
    monkeypatch.setattr(os, "lstat", lambda path: zero_ino(real_lstat(path)))
    pinned = watch_cli._pin_output(out)
    try:
        assert pinned.root_fd is not None
        # Even if the path is replaced with a fresh directory at the same name,
        # writing through _open_destination stays inside the original startup dir.
        out.rename(workdir / "original")
        out.mkdir()
        with watch_cli._open_destination(pinned, (), create=True) as dir_fd:
            assert dir_fd is not None
            fd = os.open("marker.txt", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666, dir_fd=dir_fd)
            os.close(fd)
        assert (workdir / "original" / "marker.txt").exists()
        assert not (out / "marker.txt").exists()
    finally:
        pinned.close()


@pytest.mark.usefixtures("output_access")
@pytest.mark.parametrize("extra", [[], ["--bundle"]])
def test_destination_write_permission_error_reports_output_unusable(
    workdir: Path, run_watch, monkeypatch: pytest.MonkeyPatch, extra: list[str],
) -> None:
    source = workdir / "in" / "sub" / "mail.eml"
    source.write_bytes(_eml("Mail"))
    if "--bundle" in extra:
        def deny_bundle(*_args: Any, **_kwargs: Any) -> Any:
            raise PermissionError(errno.EACCES, "Permission denied", str(workdir / "out"))

        monkeypatch.setattr(_pipeline, "_open_bundle_dir_at", deny_bundle)
        monkeypatch.setattr(_pipeline, "_collision_safe_bundle_dir", deny_bundle)
    else:
        def deny_output(*_args: Any, **_kwargs: Any) -> Any:
            raise PermissionError(errno.EACCES, "Permission denied", str(workdir / "out"))

        monkeypatch.setattr(_pipeline, "_open_collision_safe_output", deny_output)

    run = run_watch("in", "--output", "out", "--json", *extra, script=existing(1))

    assert run.code == 130
    assert [event["event"] for event in run.events] == ["started", "failed", "stopped"]
    assert run.events[1]["source"] == "sub/mail.eml"
    assert run.events[1]["error_code"] == "output_unusable"
    assert run.named("watch_error") == []


@pytest.mark.usefixtures("output_access")
@pytest.mark.parametrize("extra", [[], ["--dry-run"], ["--delete-eml"]])
@pytest.mark.parametrize("blocker", ["symlink", "file"])
def test_unusable_mirrored_directory_fails_only_its_own_messages(
    workdir: Path, run_watch, blocker: str, extra: list[str],
) -> None:
    (workdir / "outside").mkdir()
    (workdir / "out").mkdir()
    if blocker == "symlink":
        _link(workdir / "out" / "sub", workdir / "outside")
    else:
        (workdir / "out" / "sub").write_text("mine")
    blocked = [workdir / "in" / "sub" / "mail.eml", workdir / "in" / "sub" / "deep" / "low.eml"]
    for source in blocked:
        source.write_bytes(_eml("Blocked"))

    async def script(session: Session) -> AsyncIterator[list[Path]]:
        await session.wait(2)
        (workdir / "in" / "other").mkdir()
        arrival = workdir / "in" / "other" / "fine.eml"
        arrival.write_bytes(_eml("Fine"))
        yield [arrival]
        await session.wait(3)

    run = run_watch("in", "--output", "out", "--json", *extra, script=script)

    assert run.code == 130
    dry_run = "--dry-run" in extra
    failed = sorted(run.named("failed"), key=lambda event: event["source"])
    assert failed == [
        {"schema_version": 1, "event": "failed", "source": source, "output": None, "bundle": None, "success": False,
         "dry_run": dry_run, "error_code": "output_unusable"}
        for source in ("sub/deep/low.eml", "sub/mail.eml")
    ]
    assert run.named("watch_error") == []
    assert [event["source"] for event in run.named("converted")] == ["other/fine.eml"]
    assert run.events[-1]["errors"] == 2
    assert all(source.exists() for source in blocked)
    assert _files(workdir / "outside") == []
    kept = ["sub"] if blocker == "file" else []
    assert _files(workdir / "out") == ([] if dry_run else ["other/fine.md"]) + kept


@pytest.mark.skipif(not watch_cli._USE_DIR_FD, reason="needs dir_fd support")
@pytest.mark.parametrize(("code", "moved"), [(errno.EXDEV, True), (errno.EACCES, False)])
def test_bundle_move_across_devices_and_cleanup(
    workdir: Path, run_watch, monkeypatch: pytest.MonkeyPatch, code: int, moved: bool,
) -> None:
    source = workdir / "in" / "mail.eml"
    source.write_bytes(ATTACHMENT_EML)
    os.utime(source, ns=(1_700_000_000_000_000_000, 1_700_000_000_123_000_000))
    source.chmod(0o640)

    def rename(*_args: Any, **_kwargs: Any) -> None:
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(os, "rename", rename)
    descriptors = len(os.listdir("/dev/fd"))
    run = run_watch(
        "in", "--output", "cabinet", "--bundle", "--source-handling", "move", "--json", script=existing(1),
    )
    assert len(os.listdir("/dev/fd")) == descriptors
    assert run.code == 130
    assert source.exists() is not moved
    if moved:
        artifact = workdir / "cabinet" / "mail" / "mail.eml"
        assert artifact.read_bytes() == ATTACHMENT_EML
        assert (artifact.stat().st_mode & 0o777, artifact.stat().st_mtime_ns) == (0o640, 1_700_000_000_123_000_000)
        assert len(run.named("converted")) == 1
    else:
        assert len(run.named("failed")) == 1
        assert list((workdir / "cabinet").iterdir()) == []


def test_bundle_names_stay_collision_safe(workdir: Path, run_watch) -> None:
    for folder in ("in", "in/sub"):
        (workdir / folder / "mail.eml").write_bytes(ATTACHMENT_EML.replace(
            b"--B--", b"--B\nContent-Type: text/plain\nContent-Disposition: attachment; filename=note.txt\n\nmore\n--B--",
        ))
    assert run_watch("in", "--output", "cabinet", "--bundle", script=existing(2)).code == 130
    assert _files(workdir / "cabinet") == sorted(
        f"{bundle}/{name}" for bundle in ("mail", "mail-2")
        for name in ("attachments/note-2.txt", "attachments/note.txt", "mail.eml", "message.md")
    )


# --- flat mode ----------------------------------------------------------------


def test_flat_mode_keeps_subdirectories_and_sources(workdir: Path, run_watch) -> None:
    sources = {"top.eml": "Top", "sub/middle.eml": "Middle", "sub/deep/bottom.eml": "Bottom"}
    for name, subject in sources.items():
        (workdir / "in" / name).write_bytes(_eml(subject))
    (workdir / "in" / "notes.txt").write_text("not mail")

    run = run_watch("in", "--output", "new/out", script=existing(3))

    assert run.code == 130
    assert _files(workdir / "new" / "out") == ["sub/deep/bottom.md", "sub/middle.md", "top.md"]
    text = (workdir / "new" / "out" / "sub" / "middle.md").read_text(encoding="utf-8")
    assert text.startswith("---\n") and "subject: Middle" in text and text.rstrip().endswith("Hello")
    for name, subject in sources.items():
        assert (workdir / "in" / name).read_bytes() == _eml(subject)
    assert run.err == ""
    lines = run.out.splitlines()
    assert lines[0] == f"watching {workdir / 'in'} -> {workdir / 'new' / 'out'} (flat)"
    assert sorted(lines[1:-1]) == sorted(
        f"converted: {name} -> {workdir / 'new' / 'out' / Path(name).parent / (subject.lower() + '.md')}"
        for name, subject in sources.items()
    )
    assert lines[-1] == "stopped: 3 converted, 0 skipped, 0 errors"


def test_flat_mode_never_overwrites_an_existing_note(workdir: Path, run_watch) -> None:
    (workdir / "out").mkdir()
    (workdir / "out" / "same.md").write_text("mine")
    (workdir / "in" / "a.eml").write_bytes(_eml("Same"))
    assert run_watch("in", "--output", "out", script=existing(1)).code == 130
    assert (workdir / "out" / "same.md").read_text() == "mine"
    assert _files(workdir / "out") == ["same-2.md", "same.md"]


def _fail_named(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Make the rendering of one source fail with a message that quotes the email."""
    real = _pipeline._run_pipeline

    def run_pipeline(source: Path, *args: Any, **kwargs: Any) -> Any:
        if source.name == name:
            raise RuntimeError(f"cannot render {SECRET}")
        return real(source, *args, **kwargs)

    monkeypatch.setattr(_pipeline, "_run_pipeline", run_pipeline)


def test_delete_eml_removes_only_converted_sources(
    workdir: Path, run_watch, monkeypatch: pytest.MonkeyPatch,
) -> None:
    good, bad = workdir / "in" / "good.eml", workdir / "in" / "bad.eml"
    good.write_bytes(_eml("Good"))
    bad.write_bytes(_eml("Bad"))
    _fail_named(monkeypatch, "bad.eml")

    run = run_watch("in", "--output", "out", "--delete-eml", script=existing(2))

    assert run.code == 130
    assert not good.exists()
    assert bad.read_bytes() == _eml("Bad")
    assert _files(workdir / "out") == ["good.md"]
    (line,) = run.err.splitlines()
    assert line.startswith("bad.eml: ") and SECRET in line  # text mode explains the failure
    assert run.out.splitlines()[-1] == "stopped: 1 converted, 0 skipped, 1 errors"


@pytest.mark.parametrize("extra", [
    [], ["--delete-eml"], ["--bundle"], ["--bundle", "--source-handling", "move"],
])
def test_dry_run_writes_and_deletes_nothing(workdir: Path, run_watch, extra: list[str]) -> None:
    (workdir / "in" / "a.eml").write_bytes(_eml("A"))
    (workdir / "in" / "sub" / "b.eml").write_bytes(_eml("B"))
    before = sorted(workdir.rglob("*"))

    run = run_watch("in", "--output", "out", "--dry-run", "--json", *extra, script=existing(2))

    assert run.code == 130
    assert sorted(workdir.rglob("*")) == before
    assert run.events[0]["dry_run"] is True
    assert len(run.named("converted")) == 2
    for event in run.named("converted"):
        assert (event["success"], event["dry_run"]) == (True, True)
        assert event["bundle"] is None
        assert event["output"] is None
    stopped = run.events[-1]
    assert (stopped["converted"], stopped["skipped"], stopped["errors"]) == (0, 2, 0)


def test_dry_run_text_says_so(workdir: Path, run_watch) -> None:
    (workdir / "in" / "a.eml").write_bytes(_eml("A"))
    run = run_watch("in", "--output", "out", "--dry-run", script=existing(1))
    assert run.out.splitlines()[1:] == ["dry-run: a.eml -> (dry-run)", "stopped: 0 converted, 1 skipped, 0 errors"]


# --- bundle mode --------------------------------------------------------------


@pytest.mark.parametrize(("extra", "handling"), [
    ([], "copy"), (["--source-handling", "copy"], "copy"), (["--source-handling", "move"], "move"),
])
def test_bundle_mode_copies_by_default_and_moves_on_request(
    workdir: Path, run_watch, extra: list[str], handling: str,
) -> None:
    source = workdir / "in" / "sub" / "mail.eml"
    source.write_bytes(ATTACHMENT_EML)

    run = run_watch("in", "--output", "cabinet", "--bundle", *extra, "--json", script=existing(1))

    assert run.code == 130
    bundle = workdir / "cabinet" / "mail"
    assert _files(workdir / "cabinet") == ["mail/attachments/note.txt", "mail/mail.eml", "mail/message.md"]
    assert (bundle / "mail.eml").read_bytes() == ATTACHMENT_EML
    assert source.exists() is (handling == "copy")
    assert (run.events[0]["bundle"], run.events[0]["source_handling"]) == (True, handling)
    (event,) = run.named("converted")
    assert (event["source"], event["bundle"]) == ("sub/mail.eml", str(bundle))
    assert event["output"] == str(bundle / "message.md")


def test_bundle_move_keeps_the_source_of_a_failed_conversion(
    workdir: Path, run_watch, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError(f"cannot render {SECRET}")

    source = workdir / "in" / "bad.eml"
    source.write_bytes(_eml("Bad"))
    monkeypatch.setattr(_pipeline, "_build_pipeline_snapshot", fail)
    run = run_watch("in", "--output", "cabinet", "--bundle", "--source-handling", "move", "--json", script=existing(1))
    assert run.code == 130
    assert source.read_bytes() == _eml("Bad")
    assert _files(workdir / "cabinet") == []
    assert run.events[-1]["errors"] == 1
    assert SECRET not in run.out + run.err


# --- startup files, arrivals and repeats --------------------------------------


@pytest.mark.parametrize(("extra", "expected"), [
    ([], ["old.eml", "new.eml"]), (["--no-existing"], ["new.eml"]),
])
def test_no_existing_converts_only_live_arrivals(
    workdir: Path, run_watch, extra: list[str], expected: list[str],
) -> None:
    (workdir / "in" / "old.eml").write_bytes(_eml("Old"))

    async def script(session: Session) -> AsyncIterator[list[Path]]:
        await session.settle()
        await session.wait(len(expected) - 1)
        arrival = workdir / "in" / "new.eml"
        arrival.write_bytes(_eml("New"))
        yield [arrival]
        await session.wait(len(expected))
        await session.settle()

    run = run_watch("in", "--output", "out", "--json", *extra, script=script)
    assert run.handled == expected
    assert run.events[0]["include_existing"] is (not extra)
    assert _files(workdir / "out") == sorted(name.replace(".eml", ".md") for name in expected)


def test_preserved_source_converts_again_only_when_it_changes(workdir: Path, run_watch) -> None:
    source = workdir / "in" / "note.eml"
    source.write_bytes(_eml("First"))

    async def script(session: Session) -> AsyncIterator[list[Path]]:
        await session.wait(1)
        for _ in range(3):
            yield [source]
            await session.settle()
        assert session.handled == ["note.eml"]
        source.write_bytes(_eml("Second version"))
        yield [source]
        await session.wait(2)
        replacement = workdir / "replacement"
        replacement.write_bytes(_eml("Third"))
        replacement.replace(source)
        yield [source]
        await session.wait(3)
        yield [source]
        await session.settle()

    run = run_watch("in", "--output", "out", "--json", script=script)
    assert run.code == 130
    assert _files(workdir / "out") == ["first.md", "second-version.md", "third.md"]
    assert [Path(event["output"]).name for event in run.named("converted")] == [
        "first.md", "second-version.md", "third.md",
    ]
    assert run.events[-1]["files_detected"] == 3
    assert source.read_bytes() == _eml("Third")


# --- content options ----------------------------------------------------------


def test_content_flags_reach_the_converter(workdir: Path, run_watch) -> None:
    body = "Hello\n\n-- \nAlice Example\nExample Corp"
    (workdir / "in" / "note.eml").write_bytes(_eml("Note", body))
    texts = {}
    for name, flags in {
        "plain": [], "clean": ["--preset", "clean"], "override": ["--preset", "clean", "--no-strip-signatures"],
        "keep": ["--no-strip-signatures"],
    }.items():
        run = run_watch("in", "--output", name, "--json", *flags, script=existing(1))
        assert run.code == 130
        assert run.events[0]["preset"] == ("clean" if "clean" in flags else None)
        texts[name] = (workdir / name / "note.md").read_text(encoding="utf-8")
    assert "Example Corp" in texts["keep"] and "Example Corp" in texts["override"]
    assert "Example Corp" not in texts["clean"] and "Example Corp" not in texts["plain"]
    assert all("Hello" in text for text in texts.values())


def test_hidden_text_is_stripped_unless_disabled(workdir: Path, run_watch) -> None:
    (workdir / "in" / "note.eml").write_bytes(
        b"From: a@example.com\nSubject: Note\nMIME-Version: 1.0\nContent-Type: text/html\n\n"
        b'<p>Visible</p><p style="display:none">Concealed</p>\n'
    )
    for name, flags, shown in (("on", [], False), ("off", ["--no-strip-hidden-text"], True)):
        assert run_watch("in", "--output", name, *flags, script=existing(1)).code == 130
        text = (workdir / name / "note.md").read_text(encoding="utf-8")
        assert "Visible" in text
        assert ("Concealed" in text) is shown


# --- JSON events --------------------------------------------------------------


def test_json_events_are_one_ascii_object_per_line(
    workdir: Path, run_watch, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (workdir / "in" / "a-good é.eml").write_bytes(_eml("Good"))
    _fail_named(monkeypatch, "bad.eml")

    async def script(session: Session) -> AsyncIterator[list[Path]]:
        await session.wait(1)
        bad = workdir / "in" / "sub" / "bad.eml"
        bad.write_bytes(_eml(SECRET, SECRET))
        yield [bad]
        await session.wait(2)

    run = run_watch("in", "--output", "out", "--preset", "default", "--json", script=script)

    assert run.code == 130
    assert run.out.isascii() and run.out.endswith("\n")
    assert [event["event"] for event in run.events] == ["started", "converted", "failed", "stopped"]
    assert all(event["schema_version"] == 1 for event in run.events)
    started, converted, failed, stopped = run.events
    assert started == {
        "schema_version": 1, "event": "started", "input_path": str(workdir / "in"), "output_root": str(workdir / "out"),
        "bundle": False, "source_handling": None, "dry_run": False, "preset": "default", "include_existing": True,
    }
    # Unicode normalization of the name is the filesystem's.
    assert converted.pop("source").startswith("a-good ")
    assert converted == {
        "schema_version": 1, "event": "converted", "output": str(workdir / "out" / "good.md"), "bundle": None,
        "success": True, "dry_run": False,
    }
    assert failed == {
        "schema_version": 1, "event": "failed", "source": "sub/bad.eml", "output": None, "bundle": None,
        "success": False, "dry_run": False, "error_code": failed["error_code"],
    }
    assert failed["error_code"]
    assert stopped == {
        "schema_version": 1, "event": "stopped", "files_detected": 2, "converted": 1, "skipped": 0, "errors": 1,
    }
    assert SECRET not in run.out + run.err
    assert run.err == ""


@pytest.mark.parametrize("json_output", [False, True])
def test_unexpected_processing_error_keeps_the_watch_running(
    workdir: Path, run_watch, monkeypatch: pytest.MonkeyPatch, json_output: bool,
) -> None:
    (workdir / "in" / "a.eml").write_bytes(_eml("A"))
    real = _pipeline._convert

    def convert(source: Path, **kwargs: Any) -> Any:
        if source.name == "a.eml":
            raise KeyError(SECRET)
        return real(source, **kwargs)

    monkeypatch.setattr(_pipeline, "_convert", convert)

    async def script(session: Session) -> AsyncIterator[list[Path]]:
        await session.wait(1)
        arrival = workdir / "in" / "b.eml"
        arrival.write_bytes(_eml("B"))
        yield [arrival]
        await session.wait(2)

    run = run_watch("in", "--output", "out", *["--json"] * json_output, script=script)
    assert run.code == 130
    assert _files(workdir / "out") == ["b.md"]
    if json_output:
        assert run.named("watch_error") == [
            {"schema_version": 1, "event": "watch_error", "error_code": "watch_processing_error"},
        ]
        assert run.events[-1]["errors"] == 1
        assert SECRET not in run.out + run.err
        assert run.err == ""
    else:
        assert run.err == f"watch: watch_processing_error: '{SECRET}'\n"
        assert run.out.splitlines()[-1] == "stopped: 1 converted, 0 skipped, 1 errors"


# --- stdout failures ----------------------------------------------------------


class _FailingStdout(io.StringIO):
    """A stdout whose writes start to fail after ``allowed`` lines."""

    def __init__(self, error: OSError, allowed: int) -> None:
        super().__init__()
        self.error = error
        self.allowed = allowed

    def write(self, text: str) -> int:
        if self.getvalue().count("\n") >= self.allowed:
            raise self.error
        return super().write(text)


# The first write is "started", the second the conversion, the third "stopped".
@pytest.mark.parametrize("allowed", [0, 1, 2])
@pytest.mark.parametrize("json_output", [False, True])
@pytest.mark.parametrize(("error", "code"), [
    (BrokenPipeError(errno.EPIPE, "Broken pipe"), 0),
    (OSError(errno.ENOSPC, "No space left on device"), 1),
])
def test_stdout_failure_ends_the_watch(
    workdir: Path, run_watch, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    error: OSError, code: int, json_output: bool, allowed: int,
) -> None:
    (workdir / "in" / "a.eml").write_bytes(_eml("A"))
    monkeypatch.setattr(sys, "stdout", _FailingStdout(error, allowed))
    # Only the last event needs a signal: the others must end the watch themselves.
    run = run_watch(
        "in", "--output", "out", *["--json"] * json_output, stop=signal.SIGINT if allowed == 2 else None,
        script=existing(1) if allowed == 2 else None,
    )
    assert run.code == code
    if allowed == 0:
        assert run.handled == [] and _files(workdir / "out") == []
    if code == 0:
        assert run.err == ""
    elif json_output:
        assert json.loads(run.err) == {
            "stage": "watch", "error_code": "watch_stdout_write_failed", "hint": "Could not write watch events to stdout.",
        }
    else:
        assert run.err == "watch: watch_stdout_write_failed: cannot write to stdout: No space left on device\n"


@pytest.mark.parametrize("error", [
    BrokenPipeError(errno.EPIPE, "Broken pipe"), OSError(errno.ENOSPC, "No space left on device"),
])
def test_stderr_failure_exits_1(
    workdir: Path, run_watch, monkeypatch: pytest.MonkeyPatch, error: OSError,
) -> None:
    (workdir / "in" / "bad.eml").write_bytes(_eml("Bad"))
    _fail_named(monkeypatch, "bad.eml")
    broken = _FailingStdout(error, 0)
    monkeypatch.setattr(sys, "stderr", broken)
    run = run_watch("in", "--output", "out", stop=None)
    assert run.code == 1
    assert run.handled == ["bad.eml"]
    assert "watch_stdout_write_failed" not in run.out + broken.getvalue()
    # stderr that recovers explains the exit.
    monkeypatch.setattr(sys, "stderr", _FailingOnce(error))
    run = run_watch("in", "--output", "out", stop=None)
    assert run.code == 1
    assert sys.stderr.getvalue() == f"watch: watch_failed: cannot write to stderr: {error.strerror}\n"


class _FailingOnce(io.StringIO):
    def __init__(self, error: OSError) -> None:
        super().__init__()
        self.error: OSError | None = error

    def write(self, text: str) -> int:
        if self.error is not None:
            error, self.error = self.error, None
            raise error
        return super().write(text)


def test_windows_einval_on_pipe_exits_zero(
    workdir: Path, run_watch, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (workdir / "in" / "a.eml").write_bytes(_eml("A"))
    monkeypatch.setattr(watch_cli.sys, "platform", "win32")
    monkeypatch.setattr(watch_cli, "_stdout_is_pipe", lambda: True)
    monkeypatch.setattr(sys, "stdout", _FailingStdout(OSError(errno.EINVAL, "Invalid argument"), 0))
    run = run_watch("in", "--output", "out", "--json", script=None)
    assert run.code == 0
    assert run.err == ""


@pytest.mark.usefixtures("no_session")
def test_json_without_stdout_is_refused_before_anything_is_converted(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "stdout", None)
    assert cli.main(["watch", "in", "--output", "out", "--json"]) == 1
    assert json.loads(capsys.readouterr().err)["error_code"] == "watch_stdout_unavailable"
    assert not (workdir / "out").exists()


# --- signals and watcher failure ----------------------------------------------


@pytest.mark.parametrize(("name", "code"), [("SIGINT", 130), ("SIGTERM", 0), ("SIGHUP", 0)])
@pytest.mark.parametrize("json_output", [False, True])
def test_signal_stops_cleanly_and_restores_the_handlers(
    workdir: Path, run_watch, name: str, code: int, json_output: bool,
) -> None:
    if name != "SIGINT" and os.name != "posix":
        pytest.skip("POSIX signals only")
    signum = getattr(signal, name)
    before = signal.getsignal(signum)
    if name != "SIGINT":
        signal.signal(signum, signal.SIG_DFL)
    expected = signal.getsignal(signum)
    try:
        run = run_watch("in", "--output", "out", *["--json"] * json_output, stop=signum)
        assert signal.getsignal(signum) is expected
    finally:
        signal.signal(signum, before)
    assert run.code == code
    assert run.err == ""
    if json_output:
        assert [event["event"] for event in run.events] == ["started", "stopped"]
    else:
        assert run.out.splitlines()[-1] == "stopped: 0 converted, 0 skipped, 0 errors"


def test_signal_during_a_conversion_lets_it_finish(
    workdir: Path, run_watch, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (workdir / "in" / "a.eml").write_bytes(_eml("A"))
    entered, release = threading.Event(), threading.Event()
    real = _pipeline._convert

    def slow_convert(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        assert release.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(_pipeline, "_convert", slow_convert)

    async def script(session: Session) -> AsyncIterator[list[Path]]:
        async with asyncio.timeout(10):
            while not entered.is_set():
                await asyncio.sleep(0.005)
        asyncio.get_running_loop().call_later(0.1, release.set)
        for nothing in ():
            yield nothing

    run = run_watch("in", "--output", "out", "--json", script=script)
    assert run.code == 130
    assert [event["event"] for event in run.events] == ["started", "converted", "stopped"]
    assert run.events[-1]["converted"] == 1
    assert _files(workdir / "out") == ["a.md"]


def _hold_first_conversion(monkeypatch: pytest.MonkeyPatch, queued: int) -> tuple[threading.Event, threading.Event]:
    """Hold the first conversion; return (every file is queued behind it, let it finish)."""
    all_queued, release = threading.Event(), threading.Event()
    waiting: list[Path] = []
    process, convert = watch_cli._CliWatchProcessor.process_admitted_file, _pipeline._convert

    async def count(self: Any, path: Path, *args: Any, **kwargs: Any) -> object:
        waiting.append(path)
        if len(waiting) == queued:
            all_queued.set()
        return await process(self, path, *args, **kwargs)

    def held(*args: Any, **kwargs: Any) -> Any:
        assert release.wait(10)
        return convert(*args, **kwargs)

    monkeypatch.setattr(watch_cli._CliWatchProcessor, "process_admitted_file", count)
    monkeypatch.setattr(_pipeline, "_convert", held)
    return all_queued, release


async def _set(event: threading.Event) -> None:
    async with asyncio.timeout(10):
        while not event.is_set():
            await asyncio.sleep(0.005)


@pytest.mark.parametrize("cause", ["signal", "closed-pipe"])
def test_files_queued_behind_the_last_conversion_are_left_alone(
    workdir: Path, run_watch, monkeypatch: pytest.MonkeyPatch, cause: str,
) -> None:
    sources = [workdir / "in" / f"{name}.eml" for name in "abcd"]
    for source in sources:
        source.write_bytes(_eml(source.stem))
    all_queued, release = _hold_first_conversion(monkeypatch, len(sources))
    if cause == "closed-pipe":
        monkeypatch.setattr(sys, "stdout", _FailingStdout(BrokenPipeError(errno.EPIPE, "Broken pipe"), 1))

    async def script(session: Session) -> AsyncIterator[list[Path]]:
        await _set(all_queued)
        if cause == "signal":
            signal.raise_signal(signal.SIGINT)
        release.set()
        for nothing in ():
            yield nothing

    run = run_watch("in", "--output", "out", "--delete-eml", "--json", script=script, stop=None)

    assert run.code == (130 if cause == "signal" else 0)
    remaining = [source for source in sources if source.exists()]
    assert len(remaining) == 3
    assert all(source.read_bytes() == _eml(source.stem) for source in remaining)
    assert len(_files(workdir / "out")) == 1
    if cause == "signal":
        assert [event["event"] for event in run.events] == ["started", "converted", "stopped"]
        assert (run.events[-1]["files_detected"], run.events[-1]["converted"]) == (1, 1)


def test_mail_arriving_during_the_startup_scan_waits_for_started_and_existing_mail(
    workdir: Path, run_watch, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (workdir / "in" / "z-old.eml").write_bytes(_eml("Old"))
    scanned, buffered = threading.Event(), threading.Event()
    scan, process = WatchManager._snapshot_existing_eml_files, WatchManager._process_candidate
    order: list[str] = []

    def slow_scan(self: Any, directory: Path) -> list[Path]:
        found = scan(self, directory)
        scanned.set()
        assert buffered.wait(10)
        time.sleep(0.05)
        return found

    async def record(self: Any, candidate: Path, *args: Any) -> bool:
        order.append(candidate.name)
        return await process(self, candidate, *args)

    monkeypatch.setattr(WatchManager, "_snapshot_existing_eml_files", slow_scan)
    monkeypatch.setattr(WatchManager, "_process_candidate", record)

    async def script(session: Session) -> AsyncIterator[list[Path]]:
        await _set(scanned)
        arrival = workdir / "in" / "a-new.eml"
        arrival.write_bytes(_eml("New"))
        yield [arrival]
        await session.settle()
        assert order == []
        buffered.set()
        await session.wait(2)

    run = run_watch("in", "--output", "out", "--json", script=script)
    assert run.code == 130
    assert [event["event"] for event in run.events] == ["started", "converted", "converted", "stopped"]
    assert order == ["z-old.eml", "a-new.eml"]
    assert {event["source"] for event in run.named("converted")} == {"z-old.eml", "a-new.eml"}


@pytest.mark.parametrize("extra", [["--delete-eml"], ["--bundle", "--source-handling", "move"]])
def test_queued_conversions_stop_after_fatal_watcher_failure(
    workdir: Path, run_watch, monkeypatch: pytest.MonkeyPatch, extra: list[str],
) -> None:
    sources = [workdir / "in" / f"{name}.eml" for name in "abc"]
    for source in sources:
        source.write_bytes(_eml(source.stem))
    all_queued, release = threading.Event(), threading.Event()
    waiting: list[Path] = []
    process = watch_cli._CliWatchProcessor.process_admitted_file
    convert_flat = _pipeline._convert
    convert_bundle = _pipeline._convert_to_bundle_with_diagnostics

    async def count(self: Any, path: Path, *args: Any, **kwargs: Any) -> object:
        waiting.append(path)
        if len(waiting) == len(sources):
            all_queued.set()
        return await process(self, path, *args, **kwargs)

    def hold_flat(*args: Any, **kwargs: Any) -> Any:
        assert release.wait(10)
        return convert_flat(*args, **kwargs)

    def hold_bundle(*args: Any, **kwargs: Any) -> Any:
        assert release.wait(10)
        return convert_bundle(*args, **kwargs)

    monkeypatch.setattr(watch_cli._CliWatchProcessor, "process_admitted_file", count)
    monkeypatch.setattr(_pipeline, "_convert", hold_flat)
    monkeypatch.setattr(_pipeline, "_convert_to_bundle_with_diagnostics", hold_bundle)

    async def script(session: Session) -> AsyncIterator[list[Path]]:
        await _set(all_queued)
        asyncio.get_running_loop().call_later(0.05, release.set)
        raise PermissionError(errno.EACCES, "Permission denied", str(workdir / "in"))
        for nothing in ():
            yield nothing

    run = run_watch("in", "--output", "out", "--json", *extra, script=script, stop=None)

    assert run.code == 1
    assert [event["event"] for event in run.events] == ["started", "watch_error", "converted", "stopped"]
    remaining = [source for source in sources if source.exists()]
    assert len(remaining) == 2
    assert all(source.read_bytes() == _eml(source.stem) for source in remaining)
    assert run.events[-1]["converted"] == 1


@pytest.mark.parametrize("name", ["SIGINT", "SIGTERM"])
def test_signal_while_draining_does_not_hide_a_watcher_failure(
    workdir: Path, run_watch, monkeypatch: pytest.MonkeyPatch, name: str,
) -> None:
    if name != "SIGINT" and os.name != "posix":
        pytest.skip("POSIX signals only")
    (workdir / "in" / "a.eml").write_bytes(_eml("A"))
    converting, release = _hold_first_conversion(monkeypatch, 1)

    async def script(session: Session) -> AsyncIterator[list[Path]]:
        await _set(converting)
        loop = asyncio.get_running_loop()
        loop.call_later(0.05, signal.raise_signal, getattr(signal, name))
        loop.call_later(0.1, release.set)
        raise PermissionError(errno.EACCES, "Permission denied")
        yield []  # pragma: no cover - makes this an async generator

    run = run_watch("in", "--output", "out", "--json", script=script, stop=None)
    assert run.code == 1
    assert [event["event"] for event in run.events] == ["started", "watch_error", "converted", "stopped"]
    assert run.events[1]["error_code"] == "watch_permission_denied"


@pytest.mark.parametrize("json_output", [False, True])
@pytest.mark.parametrize("after_start", [False, True])
@pytest.mark.parametrize(("failure", "code"), [
    (OSError(errno.ENOSPC, f"watch limit reached {SECRET}"), "watch_processing_error"),
    (PermissionError(errno.EACCES, f"Permission denied {SECRET}"), "watch_permission_denied"),
])
def test_watcher_failure_exits_1(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    failure: OSError, code: str, after_start: bool, json_output: bool,
) -> None:
    async def failing_awatch(_directory: Path, **_kwargs: Any):
        if after_start:
            await asyncio.sleep(0.05)
        raise ExceptionGroup("unhandled errors in a TaskGroup", [failure])
        yield set()  # pragma: no cover - makes this an async generator

    monkeypatch.setattr(watch, "awatch", failing_awatch)
    assert cli.main(["watch", "in", "--output", "out", *["--json"] * json_output]) == 1
    captured = capsys.readouterr()
    if json_output:
        events = [json.loads(line) for line in captured.out.splitlines()]
        error = {"schema_version": 1, "event": "watch_error", "error_code": code}
        if after_start:
            assert [event["event"] for event in events] == ["started", "watch_error", "stopped"]
            assert events[1] == error
            assert events[2]["errors"] == 1
        else:
            assert events == [error]
        assert SECRET not in captured.out + captured.err
        assert captured.err == ""
    else:
        (line,) = captured.err.splitlines()
        assert line.startswith(f"watch: {code}: ") and SECRET in line
        assert "TaskGroup" not in line


def test_json_hides_an_unexpected_exception_that_text_mode_raises(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    async def broken_session(**_kwargs: Any) -> int:
        raise ValueError(SECRET)

    monkeypatch.setattr(watch_cli, "_run_watch_session", broken_session)
    with pytest.raises(ValueError, match=SECRET):
        cli.main(["watch", "in", "--output", "out"])
    capsys.readouterr()
    assert cli.main(["watch", "in", "--output", "out", "--json"]) == 1
    assert _json_error(capsys) == {
        "stage": "watch", "error_code": "watch_failed", "hint": "Run again without --json to see the details.",
    }


# --- the real command -----------------------------------------------------------


class _Process:
    """``dead-letter watch --json`` with the polling watcher, read line by line."""

    def __init__(self, cwd: Path, *argv: str) -> None:
        self.process = subprocess.Popen(
            [sys.executable, "-m", "dead_letter.backend.cli", "watch", *argv, "--json"],
            cwd=cwd, env={**os.environ, "WATCHFILES_FORCE_POLLING": "true"},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.events: list[dict[str, Any]] = []
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            self.events.append(json.loads(line))

    def wait_for(self, name: str, count: int = 1) -> None:
        deadline = time.monotonic() + 45
        while sum(event["event"] == name for event in self.events) < count:
            assert self.process.poll() is None, "the watch ended early"
            assert time.monotonic() < deadline, f"no {name} event in {self.events}"
            time.sleep(0.02)

    def finish(self, signum: int) -> tuple[int, bytes]:
        self.process.send_signal(signum)
        code = self.process.wait(timeout=30)
        self._reader.join(timeout=10)
        assert self.process.stderr is not None
        return code, self.process.stderr.read()

    def __enter__(self) -> _Process:
        return self

    def __exit__(self, *_exc: object) -> None:
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=30)
        self._reader.join(timeout=10)
        for stream in (self.process.stdout, self.process.stderr):
            if stream is not None:
                stream.close()


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals only")
@pytest.mark.parametrize(("signum", "code"), [(signal.SIGINT, 130), (signal.SIGTERM, 0)])
def test_real_process_converts_live_mail_and_stops_on_a_signal(workdir: Path, signum: int, code: int) -> None:
    (workdir / "in" / "old.eml").write_bytes(_eml("Old"))
    with _Process(workdir, "in", "--output", "in/out", "--no-existing") as running:
        running.wait_for("started")
        partial = workdir / "in" / "sub" / "arrival.part"
        partial.write_bytes(_eml("Arrival"))
        partial.rename(partial.with_suffix(".eml"))
        running.wait_for("converted")
        actual, err = running.finish(signum)
    assert (actual, err) == (code, b"")
    assert [event["event"] for event in running.events] == ["started", "converted", "stopped"]
    assert running.events[1]["source"] == "sub/arrival.eml"
    assert _files(workdir / "in" / "out") == ["sub/arrival.md"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX pipes only")
@pytest.mark.parametrize("extra", [[], ["--json"]])
def test_real_process_with_a_closed_pipe_exits_0_without_a_traceback(workdir: Path, extra: list[str]) -> None:
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        completed = subprocess.run(
            [sys.executable, "-m", "dead_letter.backend.cli", "watch", "in", "--output", "out", *extra],
            cwd=workdir, env={**os.environ, "WATCHFILES_FORCE_POLLING": "true"}, stdout=write_end,
            stderr=subprocess.PIPE, timeout=60, check=False,
        )
    finally:
        os.close(write_end)
    assert (completed.returncode, completed.stderr) == (0, b"")


@pytest.mark.skipif(os.name != "posix", reason="POSIX pipes only")
def test_real_process_with_a_closed_stderr_exits_1(workdir: Path) -> None:
    (workdir / "in" / "sub" / "a.eml").write_bytes(_eml("A"))
    (workdir / "out").mkdir()
    (workdir / "out" / "sub").write_text("in the way")
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        completed = subprocess.run(
            [sys.executable, "-m", "dead_letter.backend.cli", "watch", "in", "--output", "out"],
            cwd=workdir, env={**os.environ, "WATCHFILES_FORCE_POLLING": "true"}, stdout=subprocess.PIPE,
            stderr=write_end, timeout=60, check=False,
        )
    finally:
        os.close(write_end)
    # Not 120, Python's status when it cannot flush a standard stream at exit.
    assert completed.returncode == 1
    assert completed.stdout.decode().splitlines() == [f"watching {workdir / 'in'} -> {workdir / 'out'} (flat)"]
