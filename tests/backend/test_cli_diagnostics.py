"""``dead-letter diagnostics``: a read-only quality summary of one .eml file."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

from dead_letter.backend import cli
from dead_letter.core._pipeline import convert_to_bundle_with_diagnostics
from dead_letter.core.presets import BARE_FLAGS, PRESETS
from dead_letter.core.types import BundleResult, ConvertOptions, ThreadMode, ThreadOrder

from .helpers import UNKNOWN_USER, make_home_indeterminate

FIXTURES = Path(__file__).resolve().parents[1] / "core" / "fixtures"
SECRET = "SECRET raw error text"
RICH = b"""\
From: a@example.com
To: b@example.com
Subject: Rich
MIME-Version: 1.0
Content-Type: multipart/mixed; boundary="mix"

--mix
Content-Type: text/html; charset="utf-8"

<html><body><p>Hello</p><div style="display:none">HIDDEN-PAYLOAD</div>
<img src="https://t.example.com/open?id=1" width="1" height="1"></body></html>
--mix
Content-Type: application/pdf; name="a.pdf"
Content-Disposition: attachment; filename="a.pdf"
Content-Transfer-Encoding: base64

aGVsbG8=
--mix--
"""


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path.resolve()
    (root / "a.eml").write_bytes(b"From: a@example.com\nSubject: Hello there\n\nBody\n")
    (root / "rich.eml").write_bytes(RICH)
    monkeypatch.chdir(root)
    return root


def _bundle(path: Path, *, success: bool = False, **fields: Any) -> BundleResult:
    return BundleResult(
        source=path, bundle=None, markdown=None, source_artifact=None, attachments=[], success=success,
        error=None if success else fields.pop("error", SECRET), dry_run=True, **fields,
    )


def _error(capsys: pytest.CaptureFixture[str]) -> dict[str, str]:
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.isascii()
    (line,) = captured.err.splitlines()
    error = json.loads(line)
    assert set(error) == {"stage", "error_code", "hint"}
    assert error["stage"] == "diagnostics" and error["hint"]
    assert SECRET not in line and "Traceback" not in line
    return error


def _summary(capsys: pytest.CaptureFixture[str]) -> dict[str, str]:
    captured = capsys.readouterr()
    assert captured.err == ""
    return dict(line.split(": ", 1) for line in captured.out.splitlines())


@pytest.mark.parametrize("preset", [None, "clean"])
@pytest.mark.parametrize("name", ["plain_text", "html_only", "with_attachment", "reply_chain", "rich"])
def test_json_matches_a_real_bundle_and_writes_nothing(
    workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    name: str, preset: str | None,
) -> None:
    source = workdir / f"{name}.eml"
    if name != "rich":
        source.write_bytes((FIXTURES / source.name).read_bytes())
    original = source.read_bytes()
    _result, expected = convert_to_bundle_with_diagnostics(
        source, bundle_root=workdir / "cabinet", source_handling="copy",
        options=ConvertOptions(**{**BARE_FLAGS, **PRESETS.get(preset or "", {})}),
    )
    before = sorted(workdir.rglob("*"))

    def no_write(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("diagnostics wrote to disk")

    argv = [] if preset is None else ["--preset", preset]
    with monkeypatch.context() as patch:
        # Temporary directories would be gone again before the listing below.
        for function in ("mkdtemp", "mkstemp", "TemporaryDirectory", "NamedTemporaryFile"):
            patch.setattr(tempfile, function, no_write)
        patch.setattr(os, "mkdir", no_write)
        assert cli.main(["diagnostics", source.name, "--json", *argv]) == 0
        captured = capsys.readouterr()
        assert cli.main(["diagnostics", source.name, *argv]) == 0

    assert captured.err == "" and captured.out.isascii()
    envelope = json.loads(captured.out)
    assert envelope == {"schema_version": 1, "input_path": str(source), "preset": preset, "diagnostics": expected}
    assert captured.out == json.dumps(envelope, indent=2, sort_keys=True) + "\n"
    assert sorted(workdir.rglob("*")) == before
    assert source.read_bytes() == original


def test_text_summary_of_a_plain_message(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["diagnostics", "a.eml"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    lines = captured.out.splitlines()
    assert [line.split(":")[0] for line in lines] == [
        "file", "state", "selected_body", "segmentation_path", "client_hint", "confidence", "fallback_used", "warnings",
    ]
    assert lines[0] == "file: a.eml"
    assert "selected_body: plain" in lines
    assert lines[-1] == "warnings: none"


def test_text_summary_has_the_conditional_fields(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["diagnostics", "rich.eml", "--preset", "default"]) == 0
    summary = _summary(capsys)
    assert summary["attachments"] == "1 referenced, 1 retained"
    assert summary["stripped_hidden_text"] == "1 (css_display_none)"
    assert summary["stripped_images"] == (
        "1 (tracking_pixel, dimension_heuristic: https://t.example.com/open?id=1)"
    )
    assert "HIDDEN-PAYLOAD" not in str(summary)


def test_text_summary_keeps_untrusted_text_on_one_line(
    workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    hostile = "one\r\nstate: normal\x1b[2J\u2028two\u202e\x00  \udc80three"
    diagnostics = {
        "state": "degraded", "selected_body": "html", "segmentation_path": "html", "client_hint": None,
        "confidence": "medium", "fallback_used": None,
        "warnings": [
            {"code": "mime_defect", "severity": "warning", "message": hostile},
            {"code": "other", "severity": "info", "message": "plain"},
        ],
        "stripped_images": [
            {"category": "tracking_pixel", "reason": "hidden_image", "reference": hostile},
            {"category": "signature_image", "reason": "hidden_image", "reference": "data:" + "A" * 5000},
        ],
    }
    monkeypatch.setattr(cli, "core_diagnostics", lambda path, **_: (_bundle(path, success=True), diagnostics))
    assert cli.main(["diagnostics", "a.eml"]) == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert len(lines) == 9 and out.count("\n") == 9
    clean = "one state: normal [2J two three"
    assert lines[-1] == f"warnings: mime_defect (warning): {clean}; other (info): plain"
    assert lines[-2].startswith(f"stripped_images: 2 (tracking_pixel, hidden_image: {clean}; signature_image, ")
    assert lines[-2].endswith("AAA...)") and len(lines[-2]) < 400


def test_text_summary_survives_an_ascii_stdout(workdir: Path) -> None:
    (workdir / "\u00e9.eml").write_bytes((workdir / "a.eml").read_bytes())
    completed = subprocess.run(
        [sys.executable, "-m", "dead_letter.backend.cli", "diagnostics", str(workdir / "\u00e9.eml")],
        env={**os.environ, "PYTHONIOENCODING": "ascii:strict"}, capture_output=True, timeout=60, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.isascii() and completed.stdout.startswith(b"file: ")


def test_diagnostics_has_every_conversion_flag_of_convert() -> None:
    parser = cli.build_parser()
    convert = vars(parser.parse_args(["convert", "mail.eml"]))
    diagnostics = vars(parser.parse_args(["diagnostics", "mail.eml"]))
    mbox = {name for name in convert if name.startswith("mbox_")} | {"max_message_mib"}
    pst = {name for name in convert if name.startswith("pst_")} | {"bundle"}
    assert convert.keys() - diagnostics.keys() == {
        "output", "input_format", "report", "stdout", "dry_run", "delete_eml",
    } | mbox | pst
    assert diagnostics.keys() <= convert.keys()
    shared = diagnostics.keys() - {"command"}
    assert {name: convert[name] for name in shared} == {name: diagnostics[name] for name in shared}


@pytest.mark.parametrize("argv", [
    [], ["--preset", "default"], ["--preset", "raw", "--strip-hidden-text"], ["--no-strip-hidden-text"],
    ["--preset", "clean", "--no-strip-signatures", "--embed-inline-images", "--no-calendar-summary"],
    ["--thread-mode", "structured", "--thread-order", "latest-first"],
    ["--allow-fallback-on-html-error", "--allow-html-repair-on-panic"],
])
def test_options_match_convert(workdir: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> None:
    seen: list[ConvertOptions] = []

    def inspect(path: Path, *, options: ConvertOptions) -> tuple[BundleResult, None]:
        seen.append(options)
        return _bundle(path), None

    monkeypatch.setattr(cli, "core_diagnostics", inspect)
    assert cli.main(["diagnostics", "a.eml", *argv]) == 1
    (options,) = seen
    assert options == cli._to_core_options(cli.build_parser().parse_args(["convert", "a.eml", *argv]))
    for name in BARE_FLAGS:
        assert type(getattr(options, name)) is bool
    assert isinstance(options.thread_mode, ThreadMode) and isinstance(options.thread_order, ThreadOrder)


def test_core_wrapper_forces_a_dry_run(workdir: Path) -> None:
    before = sorted(workdir.rglob("*"))
    result, diagnostics = cli.core_diagnostics("a.eml", options=ConvertOptions(delete_eml=True, report=True))
    assert result.success and result.dry_run and diagnostics is not None
    assert sorted(workdir.rglob("*")) == before


@pytest.mark.parametrize(("source", "message"), [
    ("inbox", "diagnostics requires a single .eml, .emlx or .msg file, not a directory"),
    ("inbox.eml", "diagnostics requires a single .eml, .emlx or .msg file, not a directory"),
    ("inbox.zip", "diagnostics requires a single .eml, .emlx or .msg file, not a directory"),
    ("a.mbox", "diagnostics requires a single .eml, .emlx or .msg file"),
    ("missing.mbox", "diagnostics requires a single .eml, .emlx or .msg file"),
    ("a.zip", "diagnostics requires a single .eml, .emlx or .msg file"),
    ("missing.tgz", "diagnostics requires a single .eml, .emlx or .msg file"),
])
def test_unsupported_inputs_are_refused_before_reading(
    workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, source: str, message: str,
) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        pytest.fail("the input must be refused before it is read")

    monkeypatch.setattr(cli, "core_diagnostics", fail)
    for name in ("a.mbox", "a.zip"):
        (workdir / name).write_bytes(b"x")
    for name in ("inbox", "inbox.eml", "inbox.zip"):
        (workdir / name).mkdir()
    assert cli.main(["diagnostics", source]) == 1
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", f"{source}: input_unusable: {message}\n")
    assert cli.main(["diagnostics", source, "--json"]) == 1
    assert _error(capsys)["error_code"] == "input_unusable"


@pytest.mark.parametrize("source", ["notes.txt", "loop.eml"])
def test_unusable_file(workdir: Path, capsys: pytest.CaptureFixture[str], source: str) -> None:
    (workdir / "notes.txt").write_bytes(b"x")
    # Python and the OS decide whether a loop is a missing or an unusable file.
    codes = {"input_unusable"} if source == "notes.txt" else {"input_unusable", "conversion_error"}
    if source == "loop.eml":
        try:
            (workdir / source).symlink_to(workdir / source)
        except OSError:
            pytest.skip("symlinks are unavailable")
    assert cli.main(["diagnostics", source]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    (line,) = captured.err.splitlines()
    assert line.split(": ")[0] == source and line.split(": ")[1] in codes
    assert cli.main(["diagnostics", source, "--json"]) == 1
    error = _error(capsys)
    assert error["error_code"] in codes and str(workdir) not in error["hint"]


def test_missing_file_is_a_conversion_error(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["diagnostics", "missing.eml"]) == 1
    assert capsys.readouterr().err.startswith("missing.eml: conversion_error: ")
    assert cli.main(["diagnostics", "missing.eml", "--json"]) == 1
    error = _error(capsys)
    assert error["error_code"] == "conversion_error" and "missing" not in error["hint"]


def test_unknown_home(
    workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_home_indeterminate(monkeypatch)
    assert cli.main(["diagnostics", f"{UNKNOWN_USER}/x.eml"]) == 1
    assert capsys.readouterr().err.startswith("x.eml: invalid_path: ")
    assert cli.main(["diagnostics", f"{UNKNOWN_USER}/x.eml", "--json"]) == 1
    error = _error(capsys)
    assert error["error_code"] == "invalid_path" and UNKNOWN_USER not in error["hint"]


@pytest.mark.parametrize(("fallback", "repair"), [(True, True), (True, False), (False, True), (None, None)])
def test_failed_conversion(
    workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    fallback: bool | None, repair: bool | None,
) -> None:
    code = "html_markdown_failed" if fallback is not None else None
    result = _bundle(
        workdir / "a.eml", error_code=code, plain_text_fallback_available=fallback, html_repair_available=repair,
    )
    monkeypatch.setattr(cli, "core_diagnostics", lambda *_args, **_kwargs: (result, None))
    assert cli.main(["diagnostics", "a.eml"]) == 1
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", f"a.eml: {code or 'conversion_error'}: {SECRET}\n")

    assert cli.main(["diagnostics", "a.eml", "--json"]) == 1
    error = _error(capsys)
    assert error["error_code"] == (code or "conversion_error")
    assert ("--allow-fallback-on-html-error" in error["hint"]) is bool(fallback)
    assert ("--allow-html-repair-on-panic" in error["hint"]) is bool(repair)


def test_missing_diagnostics_is_an_error(
    workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "core_diagnostics", lambda path, **_: (_bundle(path, success=True), None))
    assert cli.main(["diagnostics", "a.eml"]) == 1
    assert capsys.readouterr().err.startswith("a.eml: diagnostics_failed: ")
    assert cli.main(["diagnostics", "a.eml", "--json"]) == 1
    assert _error(capsys)["error_code"] == "diagnostics_failed"


@pytest.mark.parametrize(("error", "code"), [
    (OSError(SECRET), "input_unusable"), (ValueError(SECRET), "input_unusable"),
    (RuntimeError(SECRET), "diagnostics_failed"),
])
def test_json_never_quotes_an_exception(
    workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, error: Exception, code: str,
) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(cli, "core_diagnostics", fail)
    assert cli.main(["diagnostics", "a.eml", "--json"]) == 1
    assert _error(capsys)["error_code"] == code


def test_ctrl_c_exits_130(
    workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    def interrupt(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "core_diagnostics", interrupt)
    assert cli.main(["diagnostics", "a.eml"]) == 130
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "a.eml: interrupted: diagnostics interrupted\n")
    assert cli.main(["diagnostics", "a.eml", "--json"]) == 130
    assert _error(capsys)["error_code"] == "interrupted"


def test_json_keeps_library_warnings_off_stderr(workdir: Path) -> None:
    (workdir / "a.eml").write_bytes(b"From: a@example.com\nSubject: Hi\nContent-Type: text/x-secret\n\nhello\n")
    completed = subprocess.run(
        [sys.executable, "-m", "dead_letter.backend.cli", "diagnostics", "a.eml", "--json"],
        cwd=workdir, capture_output=True, timeout=60, check=False,
    )
    assert completed.returncode == 0
    assert completed.stderr == b""
    assert json.loads(completed.stdout)["schema_version"] == 1


def test_help_has_examples_and_does_not_load_the_pipeline() -> None:
    code = (
        "import sys\n"
        "from dead_letter.backend import cli\n"
        "try:\n"
        "    cli.main(['diagnostics', '--help'])\n"
        "except SystemExit as exc:\n"
        "    assert exc.code == 0\n"
        "assert 'dead_letter.core._pipeline' not in sys.modules\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "Examples:" in completed.stdout and "--preset {default,clean,verbose,raw}" in completed.stdout


def test_a_file_named_diagnostics_needs_an_explicit_path(
    workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []
    monkeypatch.setattr(cli, "_run_convert", lambda args: seen.append(args.input_path) or 0)
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["diagnostics"])
    assert exc_info.value.code == 2
    assert cli.main(["./diagnostics"]) == 0
    assert cli.main(["convert", "diagnostics"]) == 0
    assert seen == ["./diagnostics", "diagnostics"]


def test_json_keeps_calendar_time_zones_off_stderr(workdir: Path) -> None:
    raw = (FIXTURES / "calendar_invite.eml").read_bytes().replace(
        b"DTSTART:20260306T140000Z", b"DTSTART;TZID=/PRIVATE/Europe/Berlin:20260306T140000",
    )
    (workdir / "cal.eml").write_bytes(raw)
    completed = subprocess.run(
        [sys.executable, "-m", "dead_letter.backend.cli", "diagnostics", "cal.eml", "--json"],
        cwd=workdir, capture_output=True, timeout=60, check=False,
    )
    assert completed.returncode == 0
    assert completed.stderr == b""
    assert b"PRIVATE" not in completed.stderr
    assert json.loads(completed.stdout)["schema_version"] == 1


@pytest.mark.parametrize("extra", [[], ["--json"]])
def test_subprocess_closed_pipe_exits_1_without_shutdown_error(workdir: Path, extra: list[str]) -> None:
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        completed = subprocess.run(
            [sys.executable, "-m", "dead_letter.backend.cli", "diagnostics", "a.eml", *extra],
            cwd=workdir, stdout=write_end, stderr=subprocess.PIPE, timeout=60, check=False,
        )
    finally:
        os.close(write_end)
    assert completed.returncode == 1
    assert b"Traceback" not in completed.stderr and b"Exception ignored" not in completed.stderr
    if extra:
        (line,) = completed.stderr.decode("ascii").splitlines()
        error = json.loads(line)
        assert error == {
            "stage": "diagnostics", "error_code": "diagnostics_failed",
            "hint": "Could not write diagnostics to stdout.",
        }
    else:
        assert completed.stderr.startswith(b"a.eml: diagnostics_failed: cannot write to stdout:")


@pytest.mark.parametrize("extra", [[], ["--json"]])
def test_unavailable_stdout_exits_1(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], extra: list[str],
) -> None:
    monkeypatch.setattr(sys, "stdout", None)
    assert cli.main(["diagnostics", "a.eml", *extra]) == 1
    if extra:
        (line,) = capsys.readouterr().err.splitlines()
        assert json.loads(line)["error_code"] == "diagnostics_failed"
    else:
        assert "a.eml: diagnostics_failed: cannot write to stdout:" in capsys.readouterr().err


@pytest.mark.parametrize("kind", ["text", "wrapper", "buffer"])
@pytest.mark.parametrize("extra", [[], ["--json"]])
def test_closed_stdout_exits_1(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    kind: str, extra: list[str],
) -> None:
    import io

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
    assert cli.main(["diagnostics", "a.eml", *extra]) == 1
    if extra:
        (line,) = capsys.readouterr().err.splitlines()
        assert json.loads(line)["error_code"] == "diagnostics_failed"
    else:
        assert "a.eml: diagnostics_failed: cannot write to stdout:" in capsys.readouterr().err


@pytest.mark.skipif(not hasattr(os, "set_blocking"), reason="requires os.set_blocking")
@pytest.mark.parametrize("extra", [[], ["--json"]])
def test_subprocess_unbuffered_full_nonblocking_pipe_reports_error(
    workdir: Path, extra: list[str],
) -> None:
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
            [sys.executable, "-B", "-u", "-m", "dead_letter.backend.cli", "diagnostics", "a.eml", *extra],
            cwd=workdir, stdout=write_end, stderr=subprocess.PIPE, timeout=60, check=False,
        )
    finally:
        os.close(write_end)
        os.close(read_end)
    assert completed.returncode == 1
    if extra:
        (line,) = completed.stderr.decode("ascii").splitlines()
        assert json.loads(line)["error_code"] == "diagnostics_failed"
    else:
        assert completed.stderr.startswith(b"a.eml: diagnostics_failed: cannot write to stdout:")


def test_text_error_strips_terminal_controls(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    hostile = "missing\x1b[31m\u202etest.eml"
    assert cli.main(["diagnostics", hostile]) == 1
    err = capsys.readouterr().err
    assert "\x1b" not in err and "\u202e" not in err
    assert "missing [31m test.eml: conversion_error:" in err
