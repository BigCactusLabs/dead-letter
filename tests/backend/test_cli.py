from __future__ import annotations

import argparse
import io
import json
import subprocess
import sys
from dataclasses import fields
from pathlib import Path

import pytest

from dead_letter import __version__
from dead_letter.backend import cli
from dead_letter.core.presets import BARE_FLAGS, PRESET_NAMES, PRESETS, resolve_preset_flags
from dead_letter.core.types import ConvertOptions, ConvertResult


EXPECTED_FLAGS = {
    "output",
    "strip_signatures",
    "strip_disclaimers",
    "strip_quoted_headers",
    "strip_signature_images",
    "strip_tracking_pixels",
    "strip_hidden_text",
    "embed_inline_images",
    "include_all_headers",
    "include_raw_html",
    "no_calendar_summary",
    "allow_fallback_on_html_error",
    "allow_html_repair_on_panic",
    "delete_eml",
    "dry_run",
    "thread_mode",
    "thread_order",
    "report",
    "preset",
    "json",
    "stdout",
}


def _ok_result(path: Path, *, dry_run: bool = False) -> ConvertResult:
    return ConvertResult(
        source=path,
        output=None,
        subject="Subject",
        sender="sender@example.com",
        date=None,
        attachments=[],
        success=True,
        error=None,
        dry_run=dry_run,
    )


def test_parser_contains_contract_flags() -> None:
    parser = cli.build_parser()
    convert_parser = None
    for action in parser._subparsers._actions:
        if isinstance(action, argparse._SubParsersAction):
            convert_parser = action.choices["convert"]
            break
    assert convert_parser is not None
    available = {action.dest for action in convert_parser._actions}
    assert EXPECTED_FLAGS.issubset(available)
    assert "input_path" in available


def test_cli_file_mode_calls_core_convert(monkeypatch, tmp_path: Path) -> None:
    source = tmp_path / "mail.eml"
    source.write_text("placeholder", encoding="utf-8")

    captured: dict[str, object] = {}

    def fake_convert(
        path: str | Path,
        *,
        output: str | Path | None = None,
        options: ConvertOptions | None = None,
    ) -> ConvertResult:
        captured["path"] = Path(path)
        captured["output"] = output
        captured["options"] = options
        assert isinstance(options, ConvertOptions)
        return _ok_result(Path(path), dry_run=options.dry_run)

    def fail_convert_dir(*_args: object, **_kwargs: object) -> list[ConvertResult]:
        pytest.fail("convert_dir should not be used for file input")

    monkeypatch.setattr(cli, "core_convert", fake_convert)
    monkeypatch.setattr(cli, "core_convert_dir", fail_convert_dir)

    rc = cli.main(["convert", "--dry-run", "--delete-eml", str(source)])

    assert rc == 0
    assert captured["path"] == source
    assert captured["output"] is None
    options = captured["options"]
    assert isinstance(options, ConvertOptions)
    assert options.dry_run is True
    # Kept so core can preview a deleting run; core never deletes in a dry run
    # (test_dry_run_delete_eml_previews_embedding_and_keeps_the_source).
    assert options.delete_eml is True


def test_cli_directory_mode_calls_core_convert_dir(monkeypatch, tmp_path: Path) -> None:
    input_dir = tmp_path / "in"
    input_dir.mkdir(parents=True, exist_ok=True)
    (input_dir / "one.eml").write_text("placeholder", encoding="utf-8")

    captured: dict[str, object] = {}

    def fail_convert(*_args: object, **_kwargs: object) -> ConvertResult:
        pytest.fail("convert should not be used for directory input")

    def fake_convert_dir(
        path: str | Path,
        *,
        output: str | Path | None = None,
        options: ConvertOptions | None = None,
    ) -> list[ConvertResult]:
        captured["path"] = Path(path)
        captured["output"] = output
        captured["options"] = options
        assert isinstance(options, ConvertOptions)
        return [_ok_result(Path(path) / "one.eml")]

    monkeypatch.setattr(cli, "core_convert", fail_convert)
    monkeypatch.setattr(cli, "core_convert_dir", fake_convert_dir)

    rc = cli.main([str(input_dir)])

    assert rc == 0
    assert captured["path"] == input_dir
    assert captured["output"] is None
    assert isinstance(captured["options"], ConvertOptions)


def test_convert_subcommand_calls_core_convert(monkeypatch, tmp_path: Path) -> None:
    source = tmp_path / "mail.eml"
    source.write_text("placeholder", encoding="utf-8")
    captured: dict[str, object] = {}

    def fake_convert(path, *, output=None, options=None):
        captured["path"] = Path(path)
        captured["options"] = options
        return _ok_result(Path(path))

    monkeypatch.setattr(cli, "core_convert", fake_convert)
    rc = cli.main(["convert", str(source)])
    assert rc == 0
    assert captured["path"] == source


def test_bare_path_backward_compat(monkeypatch, tmp_path: Path) -> None:
    """Bare path without 'convert' subcommand still works."""
    source = tmp_path / "mail.eml"
    source.write_text("placeholder", encoding="utf-8")
    captured: dict[str, object] = {}

    def fake_convert(path, *, output=None, options=None):
        captured["path"] = Path(path)
        return _ok_result(Path(path))

    monkeypatch.setattr(cli, "core_convert", fake_convert)
    rc = cli.main([str(source)])
    assert rc == 0
    assert captured["path"] == source


def test_doctor_subcommand_exits_zero() -> None:
    """Doctor subcommand runs without error when deps are available."""
    rc = cli.main(["doctor"])
    assert rc == 0


def test_top_level_help_does_not_route_to_convert(capsys) -> None:
    """--help at top level should show subcommands, not convert help."""
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["--help"])
    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert "convert" in captured.out
    assert "watch" in captured.out
    assert "doctor" in captured.out


def test_convert_report_flag_sets_option(monkeypatch, tmp_path: Path) -> None:
    source = tmp_path / "mail.eml"
    source.write_text("placeholder", encoding="utf-8")
    captured: dict[str, object] = {}

    def fake_convert(path, *, output=None, options=None):
        captured["options"] = options
        return _ok_result(Path(path))

    monkeypatch.setattr(cli, "core_convert", fake_convert)
    cli.main(["convert", "--report", str(source)])
    assert captured["options"].report is True


def test_convert_without_report_defaults_false(monkeypatch, tmp_path: Path) -> None:
    source = tmp_path / "mail.eml"
    source.write_text("placeholder", encoding="utf-8")
    captured: dict[str, object] = {}

    def fake_convert(path, *, output=None, options=None):
        captured["options"] = options
        return _ok_result(Path(path))

    monkeypatch.setattr(cli, "core_convert", fake_convert)
    cli.main(["convert", str(source)])
    assert captured["options"].report is False


def test_cli_report_writes_artifact_for_single_file_output_directory(tmp_path: Path) -> None:
    source = tmp_path / "mail.eml"
    output_dir = tmp_path / "out"
    source.write_text("From: sender@example.com\nSubject: Report Me\n\nHello\n", encoding="utf-8")

    rc = cli.main(["convert", str(source), "--output", str(output_dir), "--report"])

    assert rc == 0
    report_path = output_dir / ".dead-letter-report.json"
    assert report_path.exists()
    data = json.loads(report_path.read_text(encoding="utf-8"))
    assert data["job"]["input_mode"] == "file"
    assert data["summary"]["total"] == 1
    assert data["summary"]["written"] == 1


def test_cli_report_writes_artifact_for_directory_output_root(tmp_path: Path) -> None:
    input_dir = tmp_path / "inbox"
    output_dir = tmp_path / "out"
    input_dir.mkdir()
    (input_dir / "one.eml").write_text("From: sender@example.com\nSubject: One\n\nHello\n", encoding="utf-8")
    (input_dir / "two.eml").write_text("From: sender@example.com\nSubject: Two\n\nHello\n", encoding="utf-8")

    rc = cli.main(["convert", str(input_dir), "--output", str(output_dir), "--report"])

    assert rc == 0
    report_path = output_dir / ".dead-letter-report.json"
    assert report_path.exists()
    data = json.loads(report_path.read_text(encoding="utf-8"))
    assert data["job"]["input_mode"] == "directory"
    assert data["summary"]["total"] == 2
    assert data["summary"]["written"] == 2


from dead_letter.core.types import ThreadMode, ThreadOrder


def test_cli_parses_thread_mode_and_thread_order() -> None:
    parser = cli.build_parser()
    args = parser.parse_args(
        ["convert", "dummy.eml", "--thread-mode", "structured", "--thread-order", "latest-first"]
    )
    opts = cli._to_core_options(args)

    assert opts.thread_mode is ThreadMode.STRUCTURED
    assert opts.thread_order is ThreadOrder.LATEST_FIRST


def test_cli_defaults_thread_options_to_latest_oldest_first() -> None:
    parser = cli.build_parser()
    args = parser.parse_args(["convert", "dummy.eml"])
    opts = cli._to_core_options(args)

    assert opts.thread_mode is ThreadMode.LATEST
    assert opts.thread_order is ThreadOrder.OLDEST_FIRST


def test_cli_rejects_unknown_thread_mode() -> None:
    parser = cli.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["convert", "dummy.eml", "--thread-mode", "garbage"])


def test_cli_rejects_unknown_thread_order() -> None:
    parser = cli.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["convert", "dummy.eml", "--thread-order", "middle"])


def test_version_flag(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["--version"])
    assert exc_info.value.code == 0
    assert capsys.readouterr().out == f"dead-letter {__version__}\n"


# Python 3.14 argparse reads sys.stdout while the parser is built, so without the
# guard these conversions and usage errors fail there, not on 3.12 (#429).
def _close_stdout(monkeypatch: pytest.MonkeyPatch) -> io.StringIO:
    """Close ``sys.stdout``; call it in the test body, because pytest replaces a stream set by a fixture."""
    stream = io.StringIO()
    stream.close()
    monkeypatch.setattr(sys, "stdout", stream)
    return stream


def test_closed_stdout_does_not_stop_a_conversion(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    source = tmp_path / "mail.eml"
    source.write_text("From: a@example.com\nSubject: Hi\n\nHello\n", encoding="utf-8")
    output = tmp_path / "out.md"
    stream = _close_stdout(monkeypatch)

    assert cli.main(["convert", str(source), "--output", str(output)]) == 0
    assert "Hello" in output.read_text(encoding="utf-8")
    assert sys.stdout is stream, "the caller's stream must be put back"


def test_closed_stdout_keeps_usage_errors(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    stream = _close_stdout(monkeypatch)
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["convert", "--bogus"])
    assert exc_info.value.code == 2
    assert "usage: dead-letter convert" in capsys.readouterr().err
    assert sys.stdout is stream


@pytest.mark.parametrize(("argv", "expected"), [
    ([], "usage: dead-letter"), (["--help"], "usage: dead-letter"), (["--version"], f"dead-letter {__version__}"),
])
def test_closed_stdout_sends_help_and_version_to_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: list[str], expected: str,
) -> None:
    _close_stdout(monkeypatch)
    try:
        code = cli.main(argv)
    except SystemExit as exc:
        code = exc.code
    assert code == 0
    assert expected in capsys.readouterr().err


@pytest.mark.parametrize("flag", ["--help", "--version"])
def test_help_and_version_do_not_load_the_pipeline(flag: str) -> None:
    code = (
        "import sys\n"
        "from dead_letter.backend import cli\n"
        "try:\n"
        f"    cli.main([{flag!r}])\n"
        "except SystemExit as exc:\n"
        "    assert exc.code == 0\n"
        "else:\n"
        "    raise AssertionError('expected SystemExit')\n"
        "assert 'dead_letter.core._pipeline' not in sys.modules\n"
        "assert 'asyncio' not in sys.modules\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "dead-letter" in completed.stdout


@pytest.mark.parametrize(
    ("argv", "flag"),
    [
        (["--ver"], "--ver"),
        (["convert", "mail.eml", "--del"], "--del"),
        (["convert", "mail.eml", "--out=notes"], "--out=notes"),
        (["doctor", "--js"], "--js"),
        (["convert", "mail.eml", "--std"], "--std"),
        (["diagnostics", "mail.eml", "--js"], "--js"),
    ],
)
def test_abbreviated_flags_are_rejected(
    argv: list[str], flag: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def fail(*_args: object, **_kwargs: object) -> int:
        pytest.fail("an abbreviated flag must not run the command")

    monkeypatch.setattr(cli, "_run_convert", fail)
    monkeypatch.setattr(cli, "_run_doctor", fail)
    monkeypatch.setattr(cli, "_run_diagnostics", fail)
    with pytest.raises(SystemExit) as exc_info:
        cli.main(argv)
    assert exc_info.value.code == 2
    assert f"unrecognized arguments: {flag}" in capsys.readouterr().err


def test_convert_help_has_groups_and_examples(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["convert", "--help"])
    assert exc_info.value.code == 0
    lines = capsys.readouterr().out.splitlines()
    for heading in (
        "Output & execution:", "Content cleanup:", "Thread & formatting:",
        "MBOX & archive options:", "MBOX worker limits:", "Examples:",
    ):
        assert heading in lines
    assert "  dead-letter convert -- -file.eml" in lines[lines.index("Examples:"):]
    assert "  dead-letter convert mail.eml --stdout > mail.md" in lines[lines.index("Examples:"):]
    text = " ".join(" ".join(lines).split())
    assert "Write the Markdown of a single .eml, .emlx or .msg file to stdout as UTF-8, without creating any file" in text
    assert "untrusted email content" in text


def test_dash_prefixed_path_needs_convert_and_separator(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("-file.eml").write_text("placeholder", encoding="utf-8")
    captured: list[Path] = []

    def fake_convert(path, *, output=None, options=None):
        captured.append(Path(path))
        return _ok_result(Path(path))

    monkeypatch.setattr(cli, "core_convert", fake_convert)

    assert cli.main(["convert", "--", "-file.eml"]) == 0
    assert [path.name for path in captured] == ["-file.eml"]

    with pytest.raises(SystemExit) as exc_info:
        cli.main(["--", "-file.eml"])
    assert exc_info.value.code == 2
    assert len(captured) == 1
    assert "-file.eml" in capsys.readouterr().err


def test_removed_analyze_command_is_not_listed() -> None:
    assert "analyze" not in cli.SUBCOMMANDS
    assert "analyze" not in cli.build_parser().format_help()


@pytest.mark.parametrize(
    "argv",
    [
        ["analyze", "private.eml", "--provider", "typesafe", "--identity", "secret@example.test", "--api-key", "SECRET_TOKEN"],
        ["--", "analyze", "private.eml", "--identity", "secret@example.test"],
        ["analyze", "--help"],
    ],
)
def test_removed_analyze_command_exits_two_without_echoing_arguments(
    argv: list[str], capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(argv) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "removed" in captured.err
    assert "usage: dead-letter convert" not in captured.err
    for leaked in ("private.eml", "typesafe", "secret@example.test", "SECRET_TOKEN"):
        assert leaked not in captured.err


def test_removed_analyze_command_works_with_closed_stdout(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    stream = _close_stdout(monkeypatch)
    assert cli.main(["analyze", "private.eml"]) == 2
    captured = capsys.readouterr()
    assert "removed" in captured.err
    assert "private.eml" not in captured.err
    assert sys.stdout is stream


def test_literal_analyze_path_still_converts_explicitly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("analyze").write_text("placeholder", encoding="utf-8")
    captured: list[Path] = []

    def fake_convert(path, *, output=None, options=None):
        captured.append(Path(path))
        return _ok_result(Path(path))

    monkeypatch.setattr(cli, "core_convert", fake_convert)
    assert cli.main(["convert", "analyze"]) == 0
    assert cli.main(["./analyze"]) == 0
    assert [path.name for path in captured] == ["analyze", "analyze"]


def test_core_wrappers_convert_with_the_real_pipeline(tmp_path: Path) -> None:
    source = tmp_path / "mail.eml"
    source.write_text("From: sender@example.com\nSubject: Wrapped\n\nHello\n", encoding="utf-8")
    options = ConvertOptions(dry_run=True)

    assert cli.core_convert(source, options=options).subject == "Wrapped"
    assert [item.subject for item in cli.core_convert_dir(tmp_path, options=options)] == ["Wrapped"]


def _options(*argv: str) -> ConvertOptions:
    return cli._to_core_options(cli.build_parser().parse_args(["convert", "mail.eml", *argv]))


NEGATABLE_FLAGS = sorted(BARE_FLAGS.keys() - {"no_calendar_summary"})
BOOLEAN_OPTIONS = [field.name for field in fields(ConvertOptions) if field.name not in {"thread_mode", "thread_order"}]


def test_bare_flags_are_the_convert_options_defaults() -> None:
    defaults = ConvertOptions()
    assert BARE_FLAGS == {name: getattr(defaults, name) for name in BARE_FLAGS}
    assert _options() == defaults
    assert PRESET_NAMES == ("default", "clean", "verbose", "raw")


@pytest.mark.parametrize("preset", [None, *PRESETS])
def test_every_boolean_option_is_resolved_to_a_real_bool(preset: str | None) -> None:
    base = [] if preset is None else ["--preset", preset]
    expected = {**BARE_FLAGS, **(PRESETS[preset] if preset else {})}
    assert resolve_preset_flags(preset, dict.fromkeys(BARE_FLAGS)) == expected

    cases = [([], expected)]
    for name in NEGATABLE_FLAGS:
        option = name.replace("_", "-")
        cases.append(([f"--{option}"], {**expected, name: True}))
        cases.append(([f"--no-{option}"], {**expected, name: False}))
    cases.append((["--no-calendar-summary"], {**expected, "no_calendar_summary": True}))
    for extra, flags in cases:
        options = _options(*base, *extra)
        assert {name: getattr(options, name) for name in flags} == flags, extra
        for name in BOOLEAN_OPTIONS:
            assert type(getattr(options, name)) is bool, (extra, name)
        # Unlike MCP, no preset turns on HTML recovery.
        assert options.allow_fallback_on_html_error is False
        assert options.allow_html_repair_on_panic is False


@pytest.mark.parametrize(
    ("argv", "signatures", "disclaimers", "hidden", "raw_html"),
    [
        ([], True, False, True, False),
        (["--no-strip-signatures"], False, False, True, False),
        (["--preset", "default"], True, False, True, False),
        (["--preset", "default", "--no-strip-signatures"], False, False, True, False),
        (["--preset", "clean", "--no-strip-disclaimers"], True, False, True, False),
        (["--preset", "verbose"], False, False, False, True),
        (["--preset", "raw", "--strip-hidden-text"], False, False, True, False),
        (["--no-strip-hidden-text"], True, False, False, False),
    ],
)
def test_preset_and_override_table(
    argv: list[str], signatures: bool, disclaimers: bool, hidden: bool, raw_html: bool,
) -> None:
    options = _options(*argv)
    assert options.strip_signatures is signatures
    assert options.strip_disclaimers is disclaimers
    assert options.strip_hidden_text is hidden
    assert options.include_raw_html is raw_html
    assert options.allow_fallback_on_html_error is False


@pytest.mark.parametrize("argv", [["--preset", "bogus"], ["--pre", "raw"], ["--no-no-calendar-summary"]])
def test_invalid_preset_arguments_exit_2(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["convert", "mail.eml", *argv])
    assert exc_info.value.code == 2
    assert capsys.readouterr().out == ""


def test_convert_help_explains_presets(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COLUMNS", "2000")  # A narrow help text is also broken inside option names.
    with pytest.raises(SystemExit):
        cli.main(["convert", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "--preset {default,clean,verbose,raw}" in text
    assert "Omitting --preset equals '--preset default'" in text
    assert "'--preset verbose' and '--preset raw' turn off all stripping, hidden text included" in text
    assert "No preset enables --allow-fallback-on-html-error or --allow-html-repair-on-panic" in text


def test_presets_module_does_not_load_the_pipeline() -> None:
    code = (
        "import sys\n"
        "import dead_letter.core.presets\n"
        "assert 'dead_letter.core._pipeline' not in sys.modules\n"
        "assert 'asyncio' not in sys.modules\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60)


def test_preset_changes_the_converted_markdown(tmp_path: Path) -> None:
    source = tmp_path / "mail.eml"
    source.write_text("From: a@example.com\nSubject: Signed\n\nHello\n\n-- \nSIGNATURE LINE\n", encoding="utf-8")
    kept = {}
    for name, argv in {
        "bare": [], "default": ["--preset", "default"],
        "override": ["--preset", "default", "--no-strip-signatures"], "bare_override": ["--no-strip-signatures"],
    }.items():
        assert cli.main(["convert", str(source), "--output", str(tmp_path / name), *argv]) == 0
        (output,) = (tmp_path / name).glob("*.md")
        kept[name] = "SIGNATURE LINE" in output.read_text(encoding="utf-8")
    assert kept == {"bare": False, "default": False, "override": True, "bare_override": True}
