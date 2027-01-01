"""``dead-letter convert`` on Apple Mail ``.mbox`` directories."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from dead_letter.backend import cli

POSTMARK = b"From sender@example.test Thu Jun 11 00:38:38 2020\n"
MESSAGE = b"From: sender@example.test\nSubject: Hello there\n\nBody text\n\n"
EMLX = b"%d\n" % len(MESSAGE) + MESSAGE + b'<?xml version="1.0"?>\n<plist version="1.0"><dict/></plist>\n'

needs_symlinks = pytest.mark.skipif(sys.platform == "win32", reason="needs unprivileged symlinks")


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path.resolve()
    monkeypatch.chdir(root)
    return root


@pytest.fixture
def package(workdir: Path) -> Path:
    source = workdir / "Foo.mbox"
    source.mkdir()
    (source / "mbox").write_bytes((POSTMARK + MESSAGE) * 3)
    (source / "table_of_contents").write_bytes(b"\xff\x00garbage")
    return source


@pytest.fixture
def store(workdir: Path) -> Path:
    source = workdir / "INBOX.mbox"
    (source / "Messages").mkdir(parents=True)
    (source / "Messages" / "1.emlx").write_bytes(EMLX)
    (source / "Messages" / "2.partial.emlx").write_bytes(EMLX)
    return source


def tree(root: Path) -> dict[str, bytes | None]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes() if path.is_file() else None
        for path in sorted(root.rglob("*"))
    }


def succeed(capsys: pytest.CaptureFixture[str], *argv: str) -> dict[str, Any]:
    assert cli.main(["convert", *argv, "--json"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    return json.loads(captured.out)


def refuse(capsys: pytest.CaptureFixture[str], root: Path, *argv: str) -> tuple[str, dict[str, Any]]:
    """Check text and JSON refusals, which change nothing, and return both."""
    before = tree(root)
    assert cli.main(["convert", *argv]) == 1
    text = capsys.readouterr()
    assert cli.main(["convert", *argv, "--json"]) == 1
    machine = capsys.readouterr()
    assert text.out == machine.out == ""
    assert text.err.count("\n") == machine.err.count("\n") == 1
    assert tree(root) == before
    return text.err, json.loads(machine.err)


# Export packages ----------------------------------------------------------


def test_package_default_output(package: Path, capsys: pytest.CaptureFixture[str]) -> None:
    before = tree(package)
    assert cli.main(["convert", "Foo.mbox"]) == 0
    assert "3 succeeded, 0 errors" in capsys.readouterr().err
    written = sorted((package.parent / "Foo.markdown").glob("*.md"))
    assert len(written) == 3
    text = written[0].read_text(encoding="utf-8")
    assert "archive: Foo.mbox\n" in text and "package: apple_mail\n" in text
    assert tree(package) == before


@pytest.mark.parametrize("flags", [
    [], ["--mbox-bundles"], ["--mbox-timeout", "30", "--mbox-workers", "2"],
], ids=["flat", "bundles", "workers"])
def test_package_json_and_report(package: Path, capsys: pytest.CaptureFixture[str], flags: list[str]) -> None:
    result = succeed(capsys, "Foo.mbox", "--output", "out", "--report", *flags)
    out = package.parent / "out"
    assert (result["mode"], result["status"]) == ("mbox", "succeeded")
    assert (result["input_path"], result["output_root"]) == (str(package), str(out))
    assert result["summary"] == {"processed": 3, "written": 3, "skipped": 0, "errors": 0}
    assert len(list(out.glob("*/message.md" if "--mbox-bundles" in flags else "*.md"))) == 3
    report = json.loads((out / ".dead-letter-report.json").read_text(encoding="utf-8"))
    assert [entry["source"] for entry in report["results"]] == [f"Foo.mbox#message-{n:08d}" for n in (1, 2, 3)]
    assert {(entry["mbox"]["archive"], entry["mbox"]["package"]) for entry in report["results"]} == {
        ("Foo.mbox", "apple_mail"),
    }


def test_package_resume(package: Path, capsys: pytest.CaptureFixture[str]) -> None:
    first = succeed(capsys, "Foo.mbox", "--mbox-resume")
    again = succeed(capsys, "Foo.mbox", "--mbox-resume")
    assert first["output_root"] == str(package.parent / "Foo.markdown")
    assert (first["recovery_counts"]["new"], again["recovery_counts"]["reused"]) == (3, 3)


def test_package_dry_run(package: Path, capsys: pytest.CaptureFixture[str]) -> None:
    before = tree(package.parent)
    assert succeed(capsys, "Foo.mbox", "--dry-run")["summary"]["skipped"] == 3
    assert tree(package.parent) == before


@pytest.mark.parametrize(("argv", "code"), [
    (["--output", "Foo.mbox"], "apple_mail_output_inside_source"),
    (["--output", "Foo.mbox/out", "--report"], "apple_mail_output_inside_source"),
    (["--output", "Foo.mbox/out", "--dry-run"], "apple_mail_output_inside_source"),
    (["--delete-eml"], "delete_eml_unsupported"),
    (["--mbox-member", "mbox"], "archive_options_unsupported"),
    (["--mbox-staging-dir", "."], "archive_options_unsupported"),
])
def test_package_refusals(
    package: Path, capsys: pytest.CaptureFixture[str], argv: list[str], code: str,
) -> None:
    _text, error = refuse(capsys, package.parent, "Foo.mbox", *argv)
    assert error["error_code"] == code


@needs_symlinks
def test_linked_inner_mbox_is_refused(package: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (package / "mbox").rename(package.parent / "real")
    (package / "mbox").symlink_to(package.parent / "real")
    text, error = refuse(capsys, package.parent, "Foo.mbox")
    assert "regular file" in text
    assert error == {
        "error_code": "apple_mail_unsafe_package", "stage": "convert",
        "hint": "Ensure the inner mbox entry is a regular file inside the package, not a symlink or special file.",
    }


@needs_symlinks
def test_default_output_linked_into_the_package_is_refused(
    package: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    # Only the importer sees the default destination.
    (package.parent / "Foo.markdown").symlink_to(package, target_is_directory=True)
    _text, error = refuse(capsys, package.parent, "Foo.mbox")
    assert error["error_code"] == "apple_mail_output_inside_source"


# Stores of .emlx files ----------------------------------------------------


def test_store_converts_as_a_directory(store: Path, capsys: pytest.CaptureFixture[str]) -> None:
    before = tree(store)
    result = succeed(capsys, "INBOX.mbox", "--output", "out", "--report")
    assert (result["mode"], result["summary"]["written"]) == ("directory", 2)
    assert [entry["source"] for entry in result["results"]] == ["Messages/1.emlx", "Messages/2.partial.emlx"]
    out = store.parent / "out"
    assert len(list((out / "Messages").glob("*.md"))) == 2 and (out / ".dead-letter-report.json").is_file()
    assert tree(store) == before


STORE_REFUSALS = [
    ([], "apple_mail_output_required"),
    (["--report"], "apple_mail_output_required"),
    (["--output", "INBOX.mbox"], "apple_mail_output_inside_source"),
    (["--output", "INBOX.mbox/out"], "apple_mail_output_inside_source"),
    (["--output", "out", "--delete-eml"], "delete_eml_unsupported"),
    (["--delete-eml"], "delete_eml_unsupported"),
    (["--output", "out", "--mbox-bundles"], "mbox_options_unsupported"),
    (["--output", "out", "--mbox-member", "x"], "mbox_options_unsupported"),
]


@pytest.mark.parametrize("dry_run", [False, True], ids=["run", "dry-run"])
@pytest.mark.parametrize(("argv", "code"), STORE_REFUSALS)
def test_store_refusals(
    store: Path, capsys: pytest.CaptureFixture[str], argv: list[str], code: str, dry_run: bool,
) -> None:
    _text, error = refuse(capsys, store.parent, "INBOX.mbox", *argv, *(["--dry-run"] if dry_run else []))
    assert error["error_code"] == code
    assert "store" in error["hint"] or code == "mbox_options_unsupported"


def test_store_output_may_not_mirror_back_into_the_store(store: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # From the parent directory, INBOX.mbox/INBOX.mbox/3.emlx would be
    # written as INBOX.mbox/<name>.md.
    assert succeed(capsys, "INBOX.mbox", "--output", ".", "--dry-run")["summary"]["skipped"] == 2
    (store / "INBOX.mbox").mkdir()
    (store / "INBOX.mbox" / "3.emlx").write_bytes(EMLX)
    _text, error = refuse(capsys, store.parent, "INBOX.mbox", "--output", ".")
    assert error["error_code"] == "apple_mail_output_inside_source"


# Everything else ----------------------------------------------------------


def test_ambiguous_directory_is_refused(package: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (package / "Messages").mkdir()
    (package / "Messages" / "1.emlx").write_bytes(EMLX)
    text, error = refuse(capsys, package.parent, "Foo.mbox", "--output", "out")
    assert text == "Apple Mail .mbox directory contains both an inner mbox file and .emlx files\n"
    assert error == {
        "error_code": "apple_mail_ambiguous", "stage": "convert",
        "hint": "Convert a copy of the inner mbox file renamed to *.mbox, or pass the Messages/ subdirectory "
                "with --output outside the store.",
    }


def test_plain_directory_falls_through(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (workdir / "notes.mbox").mkdir()
    (workdir / "notes.mbox" / "a.eml").write_bytes(MESSAGE)
    _text, error = refuse(capsys, workdir, "notes.mbox", "--mbox-bundles")
    assert error["error_code"] == "mbox_options_unsupported"
    result = succeed(capsys, "notes.mbox")
    assert (result["mode"], result["summary"]["written"]) == ("directory", 1)
    assert (workdir / "notes.mbox" / "hello-there.md").is_file()


@pytest.mark.parametrize("fixture", ["package", "store"])
def test_single_message_commands_refuse_the_directory(
    request: pytest.FixtureRequest, capsys: pytest.CaptureFixture[str], fixture: str,
) -> None:
    source: Path = request.getfixturevalue(fixture)
    before = tree(source.parent)
    assert cli.main(["convert", source.name, "--stdout"]) == 1
    assert cli.main(["diagnostics", source.name]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "--stdout supports only" in captured.err and "not a directory" in captured.err
    assert tree(source.parent) == before
