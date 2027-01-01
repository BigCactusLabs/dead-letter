"""``dead-letter convert - --stdout``: one message from stdin to Markdown on stdout, using no files."""

from __future__ import annotations

import bz2
import errno
import gzip
import io
import os
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path
from typing import Any

import pytest

from dead_letter.backend import cli
from dead_letter.core.types import ConversionOutput, ConvertOptions, ThreadMode, _empty_metadata

FIXTURES = Path(__file__).resolve().parents[1] / "core" / "fixtures"
BODY = "Héllo wörld – 日本語 📧"
EML = (
    "From: a@example.com\nSubject: Hello there\nMIME-Version: 1.0\n"
    'Content-Type: text/plain; charset="utf-8"\nContent-Transfer-Encoding: 8bit\n\n'
    f"{BODY}\n\nSecond paragraph\n"
).encode()
NOT_SINGLE = "--stdout supports only a single .eml message on stdin, not MBOX or archive inputs\n"
POSTMARK = b"From a@example.com Thu Mar  5 10:20:00 2026\n"


class _Stdin:
    """A ``sys.stdin`` whose binary buffer is ``buffer``."""

    closed = False

    def __init__(self, buffer: Any) -> None:
        self.buffer = buffer


class _Unread(io.RawIOBase):
    def readable(self) -> bool:
        return True

    def read(self, _size: int = -1) -> bytes:
        pytest.fail("stdin was read")


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path.resolve()
    monkeypatch.chdir(root)
    return root


@pytest.fixture
def no_filesystem(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the filesystem was used")

    for name in ("resolve_user_path", "resolve_path", "path_is_dir", "path_is_file", "path_exists"):
        monkeypatch.setattr(cli, name, fail)
    for name in ("mkdtemp", "mkstemp", "TemporaryDirectory", "NamedTemporaryFile", "SpooledTemporaryFile"):
        monkeypatch.setattr(tempfile, name, fail)
    monkeypatch.setattr(os, "mkdir", fail)


def _feed(monkeypatch: pytest.MonkeyPatch, data: bytes) -> io.BytesIO:
    buffer = io.BytesIO(data)
    monkeypatch.setattr(sys, "stdin", _Stdin(buffer))
    return buffer


def _run(cwd: Path, *argv: str, data: bytes = EML, **env: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, "-m", "dead_letter.backend.cli", *argv],
        cwd=cwd, env={**os.environ, **env}, input=data, capture_output=True, timeout=60, check=False,
    )


# Output ----------------------------------------------------------------------


@pytest.mark.parametrize("argv", [
    [], ["--preset", "clean"], ["--preset", "raw"], ["--preset", "verbose", "--strip-hidden-text"],
    ["--thread-mode", "structured", "--thread-order", "latest-first", "--include-raw-html"],
    ["--allow-fallback-on-html-error", "--allow-html-repair-on-panic"],
])
@pytest.mark.parametrize("name", ["plain_text", "html_only", "with_attachment", "reply_chain", "calendar_invite"])
def test_stdin_output_is_the_file_output_with_another_source(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, capfdbinary: pytest.CaptureFixture[bytes], name: str,
    argv: list[str],
) -> None:
    source = FIXTURES / f"{name}.eml"
    assert cli.main(["convert", str(source), "--stdout", *argv]) == 0
    from_file = capfdbinary.readouterr().out

    _feed(monkeypatch, source.read_bytes())
    assert cli.main(["convert", "-", "--stdout", *argv]) == 0
    captured = capfdbinary.readouterr()
    assert captured.out == from_file.replace(f"\nsource: {source.name}\n".encode(), b"\nsource: stdin\n", 1)
    assert captured.out != from_file
    assert captured.err == b""


def test_no_file_or_temporary_directory_is_used(
    workdir: Path, no_filesystem: None, monkeypatch: pytest.MonkeyPatch, capfdbinary: pytest.CaptureFixture[bytes],
) -> None:
    buffer = _feed(monkeypatch, EML)
    assert cli.main(["convert", "-", "--stdout"]) == 0
    assert BODY.encode() in capfdbinary.readouterr().out
    assert list(workdir.iterdir()) == []
    assert not buffer.closed


def test_a_file_named_dash_needs_an_explicit_path(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, capfdbinary: pytest.CaptureFixture[bytes],
) -> None:
    (workdir / "-").write_bytes(b"not read")
    (workdir / "-.eml").write_bytes(EML)
    _feed(monkeypatch, EML)
    assert cli.main(["convert", "-", "--stdout"]) == 0
    assert b"\nsource: stdin\n" in capfdbinary.readouterr().out
    monkeypatch.setattr(sys, "stdin", _Stdin(_Unread()))
    assert cli.main(["convert", "./-.eml", "--stdout"]) == 0
    assert b"\nsource: -.eml\n" in capfdbinary.readouterr().out
    assert cli.main(["convert", "./-", "--stdout"]) == 1  # A path, so the suffix rule applies.
    assert b"Expected a .eml, .emlx or .msg file" in capfdbinary.readouterr().err


def test_options_are_passed_on(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    seen: list[tuple[str, ConvertOptions | None]] = []

    def convert(stream: Any, *, source_name: str, options: ConvertOptions | None = None) -> ConversionOutput:
        seen.append((source_name, options))
        assert b"".join(iter(lambda: stream.read(5), b"")) == EML
        return ConversionOutput(
            markdown="ok\n", metadata=_empty_metadata(), attachments=[], attachment_parts=[], diagnostics=None,
            hidden_text_stripped=True, success=True,
        )

    monkeypatch.setattr(cli, "core_convert_stream", convert)
    _feed(monkeypatch, EML)
    argv = ["--preset", "clean", "--no-strip-signatures", "--thread-mode", "structured", "--allow-html-repair-on-panic"]
    assert cli.main(["convert", "-", "--stdout", *argv]) == 0
    assert capsys.readouterr().out == "ok\n"
    assert seen == [("stdin", ConvertOptions(
        strip_signatures=False, strip_disclaimers=True, strip_quoted_headers=True, strip_tracking_pixels=True, strip_signature_images=True,
        thread_mode=ThreadMode.STRUCTURED, allow_html_repair_on_panic=True,
    ))]


@pytest.mark.parametrize("env", [
    {}, {"LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"},
    {"PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"},
])
def test_subprocess_output_is_utf8_with_lf_line_endings(workdir: Path, env: dict[str, str]) -> None:
    (workdir / "a.eml").write_bytes(EML)
    from_stdin = _run(workdir, "convert", "-", "--stdout", **env)
    from_file = _run(workdir, "convert", "a.eml", "--stdout", **env)
    assert (from_stdin.returncode, from_stdin.stderr) == (0, b"")
    assert from_stdin.stdout == from_file.stdout.replace(b"\nsource: a.eml\n", b"\nsource: stdin\n", 1)
    assert BODY.encode() in from_stdin.stdout and b"\r" not in from_stdin.stdout
    assert [path.name for path in workdir.iterdir()] == ["a.eml"]


# Usage errors ----------------------------------------------------------------


def test_bare_dash_is_not_a_shorthand_for_convert(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "stdin", _Stdin(_Unread()))
    for argv in (["-", "--stdout"], ["-"]):
        with pytest.raises(SystemExit) as raised:
            cli.main(argv)
        assert raised.value.code == 2
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("argv", [
    [], ["--output", "out.md"], ["--json"], ["--delete-eml"], ["--report"], ["--dry-run"], ["--mbox-bundles"],
])
def test_dash_requires_stdout(
    workdir: Path, no_filesystem: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    monkeypatch.setattr(sys, "stdin", _Stdin(_Unread()))
    assert cli.main(["convert", "-", *argv]) == 2
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "stdin input ('-') requires --stdout\n")
    assert list(workdir.iterdir()) == []


@pytest.mark.parametrize("argv", [
    ["--output", "out"], ["--delete-eml"], ["--report"], ["--dry-run"], ["--json"], ["--max-message-mib", "1"],
])
def test_contradictory_options_exit_2_before_stdin_is_read(
    workdir: Path, no_filesystem: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    monkeypatch.setattr(sys, "stdin", _Stdin(_Unread()))
    assert cli.main(["convert", "-", "--stdout", *argv]) == 2
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", f"--stdout cannot be combined with {argv[0]}\n")


# Refused input ---------------------------------------------------------------


def _zip() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("a.eml", EML)
    return buffer.getvalue()


def _tar(tar_format: int = tarfile.PAX_FORMAT) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tar_format) as archive:
        info = tarfile.TarInfo("a.eml")
        info.size = len(EML)
        archive.addfile(info, io.BytesIO(EML))
    return buffer.getvalue()


REFUSED = {
    "zip": _zip(), "empty-zip": b"PK\x05\x06" + b"\x00" * 18, "spanned-zip": b"PK\x07\x08rest",
    "gzip": gzip.compress(EML), "bzip2": bz2.compress(EML), "bzip2-level-1": bz2.compress(EML, 1),
    "empty-bzip2": bz2.compress(b""), "xz": b"\xfd7zXZ\x00rest",
    "7z": b"7z\xbc\xaf\x27\x1crest", "rar": b"Rar!\x1a\x07\x01\x00", "tar": _tar(), "gnu-tar": _tar(tarfile.GNU_FORMAT),
    "mbox": POSTMARK + EML, "mbox-crlf": POSTMARK.replace(b"\n", b"\r\n") + EML,
    "takeout": b"From 123@xxx Thu Mar 05 10:20:00 +0000 2026\r\n" + EML, "postmark-only": POSTMARK.rstrip(),
}


@pytest.mark.parametrize("kind", REFUSED)
def test_mbox_and_archives_are_refused(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], kind: str,
) -> None:
    monkeypatch.setattr(cli, "core_convert_stream", lambda *_args, **_kwargs: pytest.fail("the message was read"))
    data = REFUSED[kind]
    buffer = _feed(monkeypatch, data + b"\x00" * 1_000_000)
    if kind == "postmark-only":
        buffer = _feed(monkeypatch, data)
    assert cli.main(["convert", "-", "--stdout"]) == 1
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", NOT_SINGLE)
    assert buffer.tell() <= 1024  # Only the first bytes were read.


@pytest.mark.parametrize("step", [1, 3])
def test_archive_is_recognized_across_short_reads(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], step: int,
) -> None:
    monkeypatch.setattr(sys, "stdin", _Stdin(_Short(REFUSED["gzip"], step)))
    assert cli.main(["convert", "-", "--stdout"]) == 1
    assert capsys.readouterr().err == NOT_SINGLE


class _Short:
    def __init__(self, data: bytes, step: int) -> None:
        self.data, self.step = data, step

    def read(self, size: int) -> bytes:
        size = min(size, self.step)
        chunk, self.data = self.data[:size], self.data[size:]
        return chunk


@pytest.mark.parametrize("prefix", [
    b"From here on: header\n", b"From: a@b.c\nX: PK\x03\x04\n", b"BZh-Test: true\n", b"BZh9-Test: true\n",
    b"X: ".ljust(256, b"X") + b"\nustar\x00 : text\n", b"X: ".ljust(148, b"X") + b"0001234\x00".ljust(108, b"X")
    + b"\nustar : text\n" + b"Y: y\n" * 100,
    b"From here: " + b"x" * 5_000 + b"\n",
])
def test_text_that_only_resembles_a_container_is_converted(
    monkeypatch: pytest.MonkeyPatch, capfdbinary: pytest.CaptureFixture[bytes], prefix: bytes,
) -> None:
    monkeypatch.setattr(sys, "stdin", _Stdin(_Short(prefix + EML, 11)))
    assert cli.main(["convert", "-", "--stdout"]) == 0
    assert b"Second paragraph" in capfdbinary.readouterr().out


@pytest.mark.parametrize("message", [
    b"BZh-Test: true\n\nHi", b"From: x@y\n\n".ljust(257, b"X") + b"ustar is text",
    b"From: x@y\n\n".ljust(257, b"X") + b"ustar is text" * 100,
])
def test_whole_messages_that_resemble_an_archive_are_converted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], message: bytes,
) -> None:
    _feed(monkeypatch, message)
    assert cli.main(["convert", "-", "--stdout"]) == 0
    captured = capsys.readouterr()
    assert captured.err == "" and ("Hi" in captured.out or "ustar is text" in captured.out)


LONG_POSTMARK = b"From a@b" + b" " * 1_000 + b"Mon Jan  1 00:00:00 2024"


@pytest.mark.parametrize("ending", [b"\n", b"\r\n", b"\r"])
@pytest.mark.parametrize("step", [1, 7, 1033, 1 << 20])
def test_long_postmark_is_refused(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], ending: bytes, step: int,
) -> None:
    stream = _Short(LONG_POSTMARK + ending + EML + b"x" * 100_000, step)
    monkeypatch.setattr(sys, "stdin", _Stdin(stream))
    assert cli.main(["convert", "-", "--stdout"]) == 1
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", NOT_SINGLE)
    assert len(stream.data) > 100_000 - 1024  # Reading stopped soon after the line.


@pytest.mark.parametrize(("line", "refused"), [
    (LONG_POSTMARK, True),  # The input ends without a line ending.
    (b"From " + b"x" * 65_530 + b"\n" + EML, False), (b"From " + b"x" * 65_531 + b"\n" + EML, True),
    (b"From " + b"x" * 1_000_000, True),
])
def test_first_line_is_read_up_to_64_kib(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], line: bytes, refused: bool,
) -> None:
    buffer = _feed(monkeypatch, line)
    assert cli.main(["convert", "-", "--stdout"]) == (1 if refused else 0)
    assert capfd.readouterr().err == (NOT_SINGLE if refused else "")
    assert not refused or buffer.tell() <= 65_536


def test_empty_stdin(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _feed(monkeypatch, b"")
    assert cli.main(["convert", "-", "--stdout"]) == 1
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "stdin: empty_message: message input is empty\n")


def test_oversized_stdin_is_not_read_to_its_end(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from dead_letter.core.types import DEFAULT_MAX_MESSAGE_BYTES

    class Endless:
        returned = 0

        def read(self, size: int) -> bytes:
            self.returned += size
            return b"x" * size

    endless = Endless()
    monkeypatch.setattr(sys, "stdin", _Stdin(endless))
    assert cli.main(["convert", "-", "--stdout"]) == 1
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == (
        "", f"stdin: message_too_large: message exceeds max_bytes limit ({DEFAULT_MAX_MESSAGE_BYTES} bytes)\n",
    )
    # The bytes read to recognize an archive count towards the limit.
    assert endless.returned <= DEFAULT_MAX_MESSAGE_BYTES + 1 + 1024


# Unusable streams ------------------------------------------------------------


def _closed_wrapper() -> io.TextIOWrapper:
    wrapper = io.TextIOWrapper(io.BytesIO(EML), encoding="utf-8")
    wrapper.close()
    return wrapper


def _detached_wrapper() -> io.TextIOWrapper:
    wrapper = io.TextIOWrapper(io.BytesIO(EML), encoding="utf-8")
    wrapper.detach()
    return wrapper


def _closed_buffer() -> _Stdin:
    buffer = io.BytesIO(EML)
    buffer.close()
    return _Stdin(buffer)


class _Failing:
    def __init__(self, error: Exception | None) -> None:
        self.error = error

    def read(self, _size: int) -> bytes | None:
        if self.error is None:
            return None
        raise self.error


class _Chunks:
    """Returns the given chunks in turn, whatever size is asked for."""

    def __init__(self, chunks: list[Any]) -> None:
        self.chunks = chunks

    def read(self, _size: int) -> Any:
        return self.chunks.pop(0) if self.chunks else b""


@pytest.mark.parametrize(("make", "message"), [
    (lambda: None, "stdin is unavailable"),
    (_closed_wrapper, "stdin is unavailable"),
    (_detached_wrapper, "stdin is unavailable"),
    (_closed_buffer, "stdin is closed"),
    (lambda: _Stdin(_Failing(None)), "stream returned no data (would block)"),
    (lambda: _Stdin(_Failing(OSError("read\nfailed"))), "read failed"),
    (lambda: _Stdin(io.StringIO("abc")), "stream must yield bytes, not str"),
    (lambda: _Stdin(_Chunks([EML[:20], EML[20:].decode()])), "stream must yield bytes, not str"),
    (lambda: _Stdin(_Chunks([EML.ljust(1024, b"x"), "late text"])), "stream must yield bytes, not str"),
    (lambda: _Stdin(_Chunks([EML.ljust(1024, b"x"), 5])), "stream must yield bytes, not int"),
    (lambda: _Stdin(_Chunks([b"x" * 1025])), "stream returned more data than requested"),
    (lambda: _Chunks([EML]), "text stream must yield str, not bytes"),
    (lambda: _Chunks(["x" * 2048]), "stream returned more data than requested"),
])
def test_unreadable_stdin(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], make: Any, message: str,
) -> None:
    monkeypatch.setattr(sys, "stdin", make())
    assert cli.main(["convert", "-", "--stdout"]) == 1
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", f"stdin: stream_read_error: {message}\n")


def test_read_error_after_the_first_bytes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    class Truncated:
        def __init__(self) -> None:
            self.left = 1024

        def read(self, size: int) -> bytes:
            if not self.left:
                raise OSError(errno.EIO, "Input/output error")
            size = min(size, self.left)
            self.left -= size
            return b"x" * size

    monkeypatch.setattr(sys, "stdin", _Stdin(Truncated()))
    assert cli.main(["convert", "-", "--stdout"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("stdin: stream_read_error: ")


@pytest.mark.parametrize("repeat", [1, 5_000])
def test_text_only_stdin_is_read_as_utf8(
    monkeypatch: pytest.MonkeyPatch, capfdbinary: pytest.CaptureFixture[bytes], repeat: int,
) -> None:
    text = EML.decode() + f"{BODY}\n" * repeat
    _feed(monkeypatch, text.encode())
    assert cli.main(["convert", "-", "--stdout"]) == 0
    expected = capfdbinary.readouterr().out
    monkeypatch.setattr(sys, "stdin", io.StringIO(text))  # Has no .buffer.
    assert cli.main(["convert", "-", "--stdout"]) == 0
    assert capfdbinary.readouterr().out == expected


@pytest.mark.parametrize("char", ["x", "\u00e9", "\u65e5", "\U0001f4e7"])
def test_text_only_stdin_is_not_read_far_ahead(char: str) -> None:
    stream = io.StringIO(char * 10_000)
    text = cli._TextStdin(stream)
    data = b""
    while len(data) < 1024:
        chunk = text.read(1024 - len(data))
        assert chunk and len(chunk) <= 1024 - len(data)
        data += chunk
        assert len(char.encode()) * stream.tell() <= len(data) + 3  # Never more than one character ahead.
    assert data == (char * 1024).encode()[:1024]
    for size in (1, 2, 3):
        assert 0 < len(text.read(size) or b"") <= size


@pytest.mark.skipif(os.name == "nt", reason="closes a POSIX descriptor")
def test_subprocess_without_stdin(workdir: Path) -> None:
    completed = subprocess.run(
        ["/bin/sh", "-c", 'exec "$0" -m dead_letter.backend.cli convert - --stdout <&-', sys.executable],
        cwd=workdir, capture_output=True, timeout=60, check=False,
    )
    assert (completed.returncode, completed.stdout) == (1, b"")
    assert completed.stderr.startswith(b"stdin: stream_read_error: ")


# Conversion and output errors ------------------------------------------------


def test_html_failure_is_one_error_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from dead_letter.core import _pipeline

    def panic(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("panic:\nboom")

    monkeypatch.setattr(_pipeline, "html_to_markdown", panic)
    _feed(monkeypatch, b"From: a@example.com\nContent-Type: text/html\n\n<p>x</p>\n")
    assert cli.main(["convert", "-", "--stdout"]) == 1
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "stdin: html_markdown_failed: panic: boom\n")


@pytest.mark.parametrize("where", ["read", "convert"])
def test_ctrl_c_exits_130(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], where: str,
) -> None:
    def interrupt(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    buffer = _feed(monkeypatch, EML)
    if where == "read":
        broken = _Failing(None)
        monkeypatch.setattr(broken, "read", interrupt)
        monkeypatch.setattr(sys, "stdin", _Stdin(broken))
    else:
        monkeypatch.setattr(cli, "core_convert_stream", interrupt)
    assert cli.main(["convert", "-", "--stdout"]) == 130
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "stdin: interrupted: conversion interrupted\n")
    assert not buffer.closed


class _BrokenStdout(io.StringIO):
    def __init__(self, error: OSError) -> None:
        super().__init__()
        self.error = error

    def flush(self) -> None:
        raise self.error


@pytest.mark.parametrize(("error", "status", "message"), [
    (BrokenPipeError(errno.EPIPE, "Broken pipe"), 0, ""),
    (OSError(errno.ENOSPC, "No space left on device"), 1,
     "stdin: conversion_error: cannot write to stdout: No space left on device\n"),
])
def test_stdout_write_errors(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], error: OSError, status: int, message: str,
) -> None:
    _feed(monkeypatch, EML)
    monkeypatch.setattr(sys, "stdout", _BrokenStdout(error))
    assert cli.main(["convert", "-", "--stdout"]) == status
    assert capsys.readouterr().err == message


def test_subprocess_closed_output_pipe_is_silent(workdir: Path) -> None:
    read_end, write_end = os.pipe()
    os.close(read_end)  # Closed before the child starts, so its first write always fails.
    try:
        completed = subprocess.run(
            [sys.executable, "-m", "dead_letter.backend.cli", "convert", "-", "--stdout"],
            cwd=workdir, input=EML, stdout=write_end, stderr=subprocess.PIPE, timeout=60, check=False,
        )
    finally:
        os.close(write_end)
    assert (completed.returncode, completed.stderr) == (0, b"")


def test_help_documents_stdin(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(["convert", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "dead-letter convert - --stdout < mail.eml > mail.md" in text
    assert "or - with --stdout to read one .eml message from stdin" in text
