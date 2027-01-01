"""``dead-letter convert --stdout``: one .eml file to UTF-8 bytes on stdout, writing no files."""

from __future__ import annotations

import errno
import io
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from dead_letter.backend import cli
from dead_letter.core.types import ConvertOptions, ConvertResult, ThreadMode

from .helpers import UNKNOWN_USER, make_home_indeterminate

FIXTURES = Path(__file__).resolve().parents[1] / "core" / "fixtures"
BODY = "Héllo wörld – 日本語 📧"
EML = (
    "From: a@example.com\nSubject: Hello there\nMIME-Version: 1.0\n"
    'Content-Type: text/plain; charset="utf-8"\nContent-Transfer-Encoding: 8bit\n\n'
    f"{BODY}\n\nSecond paragraph\n"
).encode()


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path.resolve()
    (root / "a.eml").write_bytes(EML)
    monkeypatch.chdir(root)
    return root


@pytest.fixture
def unread(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        pytest.fail("the input must be refused before it is read")

    for name in ("core_convert", "core_convert_dir", "core_render_markdown"):
        monkeypatch.setattr(cli, name, fail)


def _failure(path: Path, **fields: str | None) -> ConvertResult:
    return ConvertResult(
        source=path, output=None, subject="", sender="unknown", date=None, attachments=[],
        success=False, dry_run=False, error=fields.get("error"), error_code=fields.get("error_code"),
    )


def _run(cwd: Path, *argv: str, **env: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, "-m", "dead_letter.backend.cli", "convert", *argv],
        cwd=cwd, env={**os.environ, **env}, capture_output=True, timeout=60, check=False,
    )


@pytest.mark.parametrize("argv", [
    [], ["--preset", "clean"], ["--thread-mode", "structured", "--include-all-headers", "--include-raw-html"],
])
@pytest.mark.parametrize("name", ["plain_text", "html_only", "with_attachment", "reply_chain", "calendar_invite"])
def test_stdout_is_the_file_convert_writes(
    workdir: Path, capfdbinary: pytest.CaptureFixture[bytes], name: str, argv: list[str],
) -> None:
    source = str(FIXTURES / f"{name}.eml")
    assert cli.main(["convert", source, "--output", "out.md", *argv]) == 0
    capfdbinary.readouterr()

    assert cli.main(["convert", source, "--stdout", *argv]) == 0
    captured = capfdbinary.readouterr()
    assert captured.out == (workdir / "out.md").read_bytes()
    assert captured.err == b""


def test_stdout_creates_no_files_or_temporary_directories(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, capfdbinary: pytest.CaptureFixture[bytes],
) -> None:
    def no_write(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("--stdout wrote to disk")

    before = sorted(workdir.rglob("*"))
    with monkeypatch.context() as patch:
        # Temporary directories would be gone again before the listing below.
        for function in ("mkdtemp", "mkstemp", "TemporaryDirectory", "NamedTemporaryFile"):
            patch.setattr(tempfile, function, no_write)
        patch.setattr(os, "mkdir", no_write)
        assert cli.main(["a.eml", "--stdout"]) == 0
    assert BODY.encode() in capfdbinary.readouterr().out
    assert sorted(workdir.rglob("*")) == before
    assert (workdir / "a.eml").read_bytes() == EML


def test_stdout_passes_the_resolved_options(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[ConvertOptions] = []

    def render(path: Path, *, options: ConvertOptions) -> tuple[ConvertResult, str]:
        seen.append(options)
        result = _failure(path)
        result.success = True
        return result, "ok\n"

    monkeypatch.setattr(cli, "core_render_markdown", render)
    argv = ["--preset", "clean", "--no-strip-signatures", "--thread-mode", "structured", "--allow-html-repair-on-panic"]
    assert cli.main(["convert", "a.eml", "--stdout", *argv]) == 0
    assert seen == [ConvertOptions(
        strip_signatures=False, strip_disclaimers=True, strip_quoted_headers=True, strip_tracking_pixels=True, strip_signature_images=True,
        thread_mode=ThreadMode.STRUCTURED, allow_html_repair_on_panic=True,
    )]


@pytest.mark.parametrize("argv", [
    ["--output", "out"], ["--output", ""], ["--delete-eml"], ["--report"], ["--dry-run"], ["--json"],
    ["--mbox-bundles"], ["--mbox-resume"], ["--mbox-unescape", "mboxrd"], ["--mbox-unescape", "preserve"],
    ["--mbox-unescape", "mboxrd", "--mbox-unescape", "preserve"], ["--max-message-mib", "1"],
    ["--max-message-mib", "64"], ["--mbox-timeout", "1"], ["--mbox-memory-mib", "1"],
    ["--mbox-cpu-seconds", "1"], ["--mbox-max-output-mib", "1"], ["--mbox-member", "x.mbox"],
    ["--mbox-staging-dir", "stage"],
])
@pytest.mark.parametrize("extra", [[], ["--json"]])
@pytest.mark.parametrize("source", ["a.eml", "missing.mbox"])
def test_contradictory_options_exit_2_before_the_path_is_checked(
    workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, unread: None,
    argv: list[str], extra: list[str], source: str,
) -> None:
    def fail(*_args: object, **_kwargs: object) -> Path:
        pytest.fail("the options must be refused before the filesystem is used")

    monkeypatch.setattr(cli, "resolve_user_path", fail)
    before = sorted(workdir.rglob("*"))
    assert cli.main(["convert", source, "--stdout", *argv, *extra]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    (line,) = captured.err.splitlines()
    assert line.startswith("--stdout cannot be combined with ")  # Plain text, also with --json.
    assert argv[0] in line
    assert sorted(workdir.rglob("*")) == before


def test_every_contradictory_option_is_named(capsys: pytest.CaptureFixture[str], unread: None) -> None:
    assert cli.main([
        "convert", "a.eml", "--stdout", "--report", "--json", "--mbox-bundles", "--mbox-unescape", "preserve",
    ]) == 2
    assert capsys.readouterr().err == (
        "--stdout cannot be combined with --report, --json, --mbox-bundles, --mbox-unescape\n"
    )


@pytest.mark.parametrize(("source", "message"), [
    ("a.mbox", "not MBOX or archive inputs"), ("missing.mbox", "not MBOX or archive inputs"),
    ("a.zip", "not MBOX or archive inputs"), ("missing.tar.gz", "not MBOX or archive inputs"),
    ("inbox", "not a directory"), ("inbox.zip", "not a directory"), ("inbox.eml", "not a directory"),
])
def test_unsupported_inputs_exit_1_before_reading(
    workdir: Path, capsys: pytest.CaptureFixture[str], unread: None, source: str, message: str,
) -> None:
    for name in ("a.mbox", "a.zip"):
        (workdir / name).write_bytes(b"x")
    for name in ("inbox", "inbox.zip", "inbox.eml"):
        (workdir / name).mkdir()
    assert cli.main(["convert", source, "--stdout"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"--stdout supports only a single .eml, .emlx or .msg file, {message}\n"


def test_unknown_home_exits_1(
    workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, unread: None,
) -> None:
    make_home_indeterminate(monkeypatch)
    assert cli.main(["convert", f"{UNKNOWN_USER}/x.eml", "--stdout"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "x.eml: conversion_error: input path names a home directory that cannot be determined\n"


@pytest.mark.parametrize("source", ["missing.eml", "notes.txt", "missing.txt", "loop.eml"])
def test_unusable_input_is_one_error_line(workdir: Path, capsys: pytest.CaptureFixture[str], source: str) -> None:
    (workdir / "notes.txt").write_bytes(EML)
    if source == "loop.eml":
        try:
            (workdir / source).symlink_to(workdir / source)
        except OSError:
            pytest.skip("symlinks are unavailable")
    assert cli.main(["convert", source, "--stdout"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    (line,) = captured.err.splitlines()
    assert line.startswith(f"{source}: conversion_error: ")


@pytest.mark.parametrize(("error", "code", "expected"), [
    ("two\nlines", "html_markdown_failed", "a.eml: html_markdown_failed: two lines\n"),
    (None, None, "a.eml: conversion_error: unknown conversion error\n"),
])
def test_failed_conversion_writes_nothing_to_stdout(
    workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    error: str | None, code: str | None, expected: str,
) -> None:
    monkeypatch.setattr(
        cli, "core_render_markdown", lambda path, **_: (_failure(path, error=error, error_code=code), None),
    )
    assert cli.main(["convert", "a.eml", "--stdout"]) == 1
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", expected)


def test_ctrl_c_exits_130(
    workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    def interrupt(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "core_render_markdown", interrupt)
    assert cli.main(["convert", "a.eml", "--stdout"]) == 130
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "a.eml: interrupted: conversion interrupted\n")


def test_a_text_only_stdout_is_supported(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stream = io.StringIO()  # Has no .buffer.
    monkeypatch.setattr(sys, "stdout", stream)
    assert cli.main(["convert", "a.eml", "--stdout"]) == 0
    assert BODY in stream.getvalue()


class _BrokenStdout(io.StringIO):
    def __init__(self, error: OSError) -> None:
        super().__init__()
        self.error = error

    def flush(self) -> None:
        raise self.error


@pytest.mark.parametrize(("error", "status", "message"), [
    (BrokenPipeError(errno.EPIPE, "Broken pipe"), 0, ""),
    (OSError(errno.ENOSPC, "No space left on device"), 1,
     "a.eml: conversion_error: cannot write to stdout: No space left on device\n"),
])
def test_stdout_write_errors(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    error: OSError, status: int, message: str,
) -> None:
    monkeypatch.setattr(sys, "stdout", _BrokenStdout(error))
    assert cli.main(["convert", "a.eml", "--stdout"]) == status
    assert capsys.readouterr().err == message


@pytest.mark.parametrize("env", [
    # Without locale coercion the C locale gives an ASCII text layer.
    {"LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"},
    {"PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"},
])
def test_subprocess_output_is_utf8_with_lf_line_endings(workdir: Path, env: dict[str, str]) -> None:
    completed = _run(workdir, "a.eml", "--stdout", **env)
    assert completed.returncode == 0, completed.stderr
    assert completed.stderr == b""
    assert BODY.encode() in completed.stdout
    assert b"\n" in completed.stdout and b"\r" not in completed.stdout

    assert _run(workdir, "a.eml", "--output", "out.md").returncode == 0
    assert completed.stdout == (workdir / "out.md").read_bytes()


@pytest.mark.parametrize("lines", [1, 50_000])  # Below and above every pipe and stream buffer.
def test_subprocess_closed_pipe_is_silent(workdir: Path, lines: int) -> None:
    (workdir / "a.eml").write_bytes(EML + b"another line of text\n" * lines)
    read_end, write_end = os.pipe()
    os.close(read_end)  # Closed before the child starts, so its first write always fails.
    try:
        completed = subprocess.run(
            [sys.executable, "-m", "dead_letter.backend.cli", "convert", "a.eml", "--stdout"],
            cwd=workdir, stdout=write_end, stderr=subprocess.PIPE, timeout=60, check=False,
        )
    finally:
        os.close(write_end)
    assert completed.stderr == b""
    assert completed.returncode == 0


def test_subprocess_reader_that_stops_early_is_silent(workdir: Path) -> None:
    (workdir / "a.eml").write_bytes(EML + b"another line of text\n" * 50_000)
    with subprocess.Popen(
        [sys.executable, "-m", "dead_letter.backend.cli", "convert", "a.eml", "--stdout"],
        cwd=workdir, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as process:
        assert process.stdout is not None and process.stderr is not None
        assert process.stdout.readline() == b"---\n"
        process.stdout.close()
        assert process.stderr.read() == b""
        assert process.wait(timeout=60) == 0


class _ChunkedBuffer:
    def __init__(self, *, step: int | None) -> None:
        self.step = step
        self.written = bytearray()
        self.flushed = False

    def write(self, data: memoryview) -> int | None:
        if self.step is None:
            return None
        chunk = bytes(data[:self.step])
        self.written.extend(chunk)
        return len(chunk)

    def flush(self) -> None:
        self.flushed = True


class _FakeBinaryStdout:
    def __init__(self, buffer: _ChunkedBuffer) -> None:
        self.buffer = buffer


def test_short_buffer_writes_loop_to_completion(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    buf = _ChunkedBuffer(step=7)
    monkeypatch.setattr(sys, "stdout", _FakeBinaryStdout(buf))
    assert cli.main(["convert", "a.eml", "--stdout"]) == 0
    assert buf.flushed is True
    assert BODY.encode() in bytes(buf.written)


def test_unbuffered_stalled_write_reports_error(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "stdout", _FakeBinaryStdout(_ChunkedBuffer(step=None)))
    assert cli.main(["convert", "a.eml", "--stdout"]) == 1
    assert "cannot write to stdout:" in capsys.readouterr().err


@pytest.mark.skipif(not hasattr(os, "set_blocking"), reason="requires os.set_blocking")
def test_subprocess_unbuffered_full_nonblocking_pipe_reports_error(workdir: Path) -> None:
    read_end, write_end = os.pipe()
    try:
        os.set_blocking(write_end, False)
        for size in (4096, 1):
            while True:
                try:
                    os.write(write_end, b"x" * size)
                except BlockingIOError:
                    break
        completed = subprocess.run(
            [sys.executable, "-B", "-u", "-m", "dead_letter.backend.cli", "convert", "a.eml", "--stdout"],
            cwd=workdir, stdout=write_end, stderr=subprocess.PIPE, timeout=60, check=False,
        )
    finally:
        os.close(write_end)
        os.close(read_end)
    assert completed.returncode == 1
    assert b"cannot write to stdout:" in completed.stderr


def test_unavailable_stdout_exits_1(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "stdout", None)
    assert cli.main(["convert", "a.eml", "--stdout"]) == 1
    assert "cannot write to stdout:" in capsys.readouterr().err


@pytest.mark.parametrize("kind", ["text", "wrapper", "buffer"])
def test_closed_stdout_exits_1(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], kind: str,
) -> None:
    if kind == "text":
        stream: object = io.StringIO()
        stream.close()  # type: ignore[attr-defined]
    else:
        wrapper = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        if kind == "wrapper":
            wrapper.close()
        else:
            wrapper.buffer.close()
        stream = wrapper
    monkeypatch.setattr(sys, "stdout", stream)
    assert cli.main(["convert", "a.eml", "--stdout"]) == 1
    assert "cannot write to stdout:" in capsys.readouterr().err


@pytest.mark.parametrize(("is_pipe", "expected_rc"), [(True, 0), (False, 1)])
def test_windows_einval_only_succeeds_for_pipes(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    is_pipe: bool, expected_rc: int,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(cli, "_stdout_is_pipe", lambda: is_pipe)
    monkeypatch.setattr(sys, "stdout", _BrokenStdout(OSError(errno.EINVAL, "Invalid argument")))
    assert cli.main(["convert", "a.eml", "--stdout"]) == expected_rc
    err = capsys.readouterr().err
    assert (err == "") is is_pipe


def test_error_output_strips_terminal_controls(
    workdir: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    hostile = "missing\x1b[31m\u202etest.eml"
    assert cli.main(["convert", hostile, "--stdout"]) == 1
    err = capsys.readouterr().err
    assert "\x1b" not in err and "\u202e" not in err
    assert "missing [31m test.eml: conversion_error:" in err
