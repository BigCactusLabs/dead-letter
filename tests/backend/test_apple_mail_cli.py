"""``dead-letter convert`` on Apple Mail ``.mbox`` directories."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from dead_letter.backend import cli, mbox_cli
from dead_letter.core import apple_mail
from dead_letter.core.types import ConvertOptions

POSTMARK = b"From sender@example.test Thu Jun 11 00:38:38 2020\n"
MESSAGE = b"From: sender@example.test\nSubject: Hello there\n\nBody text\n\n"
EMLX = b"%d\n" % len(MESSAGE) + MESSAGE + b'<?xml version="1.0"?>\n<plist version="1.0"><dict/></plist>\n'

needs_symlinks = pytest.mark.skipif(sys.platform == "win32", reason="needs unprivileged symlinks")
# Output through directory descriptors, and the checks by path used elsewhere.
BOTH_OUTPUTS = pytest.mark.parametrize("dir_fd", [
    pytest.param(True, marks=pytest.mark.skipif(not apple_mail._USE_DIR_FD, reason="needs directory descriptors")),
    False,
], ids=["fd", "path"])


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


# Changes during a run -----------------------------------------------------


def after_classification(monkeypatch: pytest.MonkeyPatch, change: Callable[[], object]) -> list[Path]:
    """Run ``change`` right after each classification; returns the classified paths."""
    real, classified = apple_mail.classify_apple_mail_mbox, []

    def classify(directory: str | Path) -> apple_mail.AppleMailMboxClassification:
        found = real(directory)
        classified.append(Path(directory))
        change()
        return found

    monkeypatch.setattr(apple_mail, "classify_apple_mail_mbox", classify)
    return classified


def fail_scandir(monkeypatch: pytest.MonkeyPatch, directory: Path) -> None:
    """Make only the first listing of ``directory`` fail."""
    real, failed = os.scandir, []

    def scandir(listed: Any) -> Any:
        if not failed and os.path.samestat(os.stat(listed), os.stat(directory)):
            failed.append(True)
            raise PermissionError(13, "Permission denied")
        return real(listed)

    monkeypatch.setattr(os, "scandir", scandir)


@pytest.mark.parametrize("flags", [["--delete-eml"], ["--output", "out"], ["--delete-eml", "--json"]])
def test_a_store_that_cannot_be_listed_is_not_converted(
    store: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], flags: list[str],
) -> None:
    before = tree(store.parent)
    monkeypatch.setattr(cli, "core_convert_dir", lambda *_a, **_k: pytest.fail("converted an unclassified store"))
    fail_scandir(monkeypatch, store / "Messages")
    assert cli.main(["convert", "INBOX.mbox", *flags]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    if "--json" in flags:
        assert json.loads(captured.err)["error_code"] == "input_unusable"
    assert tree(store.parent) == before


def test_messages_appearing_in_a_plain_directory_are_left_alone(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    source = workdir / "notes.mbox"
    source.mkdir()
    (source / "a.eml").write_bytes(MESSAGE)

    def appear() -> None:
        (source / "late.emlx").write_bytes(EMLX)
        if sys.platform != "win32":
            (source / "b.eml").symlink_to(source / "late.emlx")

    after_classification(monkeypatch, appear)
    status = cli.main(["convert", "notes.mbox", "--delete-eml", "--json"])
    result = json.loads(capsys.readouterr().out)
    written = [entry["source"] for entry in result["results"] if entry["success"]]
    assert written == ["a.eml"] and not (source / "a.eml").exists()
    assert (source / "late.emlx").read_bytes() == EMLX
    assert status == (0 if sys.platform == "win32" else 1)
    assert len(list(source.glob("*.md"))) == 1


@needs_symlinks
@BOTH_OUTPUTS
@pytest.mark.parametrize("dry_run", [False, True], ids=["run", "dry-run"])
@pytest.mark.parametrize("target", ["INBOX.mbox/Messages", "INBOX.mbox", "elsewhere"])
def test_linked_mirrored_directory_is_refused(
    store: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    target: str, dry_run: bool, dir_fd: bool,
) -> None:
    monkeypatch.setattr(apple_mail, "_USE_DIR_FD", dir_fd)
    for name in ("out", "elsewhere"):
        (store.parent / name).mkdir()
    (store.parent / "out" / "Messages").symlink_to(store.parent / target, target_is_directory=True)
    _text, error = refuse(
        capsys, store.parent, "INBOX.mbox", "--output", "out", "--report", *(["--dry-run"] if dry_run else []),
    )
    assert error["error_code"] == "apple_mail_output_inside_source"


def test_mirrored_directory_spelled_in_another_case_is_refused(
    workdir: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    store = workdir / "Mail" / "INBOX.mbox"
    (store / "inbox.mbox").mkdir(parents=True)
    (store / "inbox.mbox" / "3.emlx").write_bytes(EMLX)
    if not (workdir / "MAIL").exists():
        pytest.skip("needs a case-insensitive volume")
    for output in ("Mail", "MAIL"):
        _text, error = refuse(capsys, workdir, "Mail/INBOX.mbox", "--output", output)
        assert error["error_code"] == "apple_mail_output_inside_source"


@needs_symlinks
@BOTH_OUTPUTS
@pytest.mark.parametrize("when", ["pinned", "writing"])
@pytest.mark.parametrize("swapped", ["out", "out/Messages"])
def test_output_swapped_for_a_link_during_the_run(
    store: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    swapped: str, when: str, dir_fd: bool,
) -> None:
    monkeypatch.setattr(apple_mail, "_USE_DIR_FD", dir_fd)
    before = tree(store)
    (store.parent / "out" / "Messages").mkdir(parents=True)
    target = store.parent / swapped

    name = "pin" if when == "pinned" else "check_directory"
    real = getattr(apple_mail.StoreOutput, name)

    def swap(self: apple_mail.StoreOutput, *args: Any) -> Any:
        if when == "pinned":
            real(self, *args)
        if not target.is_symlink():
            target.rename(store.parent / "moved")
            target.symlink_to(store if swapped == "out" else store / "Messages", target_is_directory=True)
        return None if when == "pinned" else real(self, *args)

    # The first pin happens before the run; the swap follows the second one.
    real_convert = apple_mail.convert_mail_store

    def convert(*args: Any, **kwargs: Any) -> Any:
        monkeypatch.setattr(apple_mail.StoreOutput, name, swap)
        return real_convert(*args, **kwargs)

    monkeypatch.setattr(apple_mail, "convert_mail_store", convert)
    assert cli.main(["convert", "INBOX.mbox", "--output", "out", "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["summary"] == {"total": 2, "written": 0, "skipped": 0, "errors": 2}
    assert tree(store) == before
    assert not list(store.parent.rglob("*.md"))


@BOTH_OUTPUTS
def test_store_output_is_the_same_by_descriptor_and_by_path(
    store: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], dir_fd: bool,
) -> None:
    monkeypatch.setattr(apple_mail, "_USE_DIR_FD", dir_fd)
    before = tree(store)
    result = succeed(capsys, "INBOX.mbox", "--output", "new/out", "--report")
    out = store.parent / "new" / "out"
    assert [Path(entry["output"]).relative_to(out).as_posix() for entry in result["results"]] == [
        "Messages/hello-there.md", "Messages/hello-there-2.md",
    ]
    assert result["report_path"] == str(out / ".dead-letter-report.json")
    assert sorted(tree(out)) == [
        ".dead-letter-report.json", "Messages", "Messages/hello-there-2.md", "Messages/hello-there.md",
    ]
    assert tree(store) == before


def test_store_output_that_is_a_file(store: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (store.parent / "out").write_bytes(b"")
    _text, error = refuse(capsys, store.parent, "INBOX.mbox", "--output", "out")
    assert error["error_code"] == "output_unusable"


@needs_symlinks
@BOTH_OUTPUTS
def test_store_report_goes_to_the_resolved_output(
    store: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], dir_fd: bool,
) -> None:
    monkeypatch.setattr(apple_mail, "_USE_DIR_FD", dir_fd)
    external = store.parent / "external"
    external.mkdir()
    (store / "export.md").symlink_to(external, target_is_directory=True)
    before = sorted(tree(store))
    result = succeed(capsys, "INBOX.mbox", "--output", "INBOX.mbox/export.md", "--report")
    assert result["report_path"] == str(external / ".dead-letter-report.json")
    assert (external / ".dead-letter-report.json").is_file()
    assert not (store / ".dead-letter-report.json").exists()
    assert [name for name in sorted(tree(store)) if not name.startswith("export.md/")] == before


@needs_symlinks
@BOTH_OUTPUTS
def test_store_report_is_not_published_through_a_swapped_output(
    store: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], dir_fd: bool,
) -> None:
    monkeypatch.setattr(apple_mail, "_USE_DIR_FD", dir_fd)
    before = tree(store)
    real = cli.build_report

    def swapped(**kwargs: Any) -> dict[str, Any]:
        (store.parent / "out").rename(store.parent / "moved")
        (store.parent / "out").symlink_to(store, target_is_directory=True)
        return real(**kwargs)

    monkeypatch.setattr(cli, "build_report", swapped)
    assert cli.main(["convert", "INBOX.mbox", "--output", "out", "--report", "--json"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and json.loads(captured.err)["error_code"] == "report_write_failed"
    assert tree(store) == before
    assert not list(store.parent.rglob(".dead-letter-report*"))


@pytest.mark.parametrize(("flags", "code"), [
    ([], "mbox_archive_error"),
    (["--mbox-timeout", "30", "--mbox-workers", "2"], "mbox_archive_error"),
    (["--mbox-resume"], "mbox_resume_conflict"),
])
def test_package_is_bound_to_its_first_classification(
    package: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], flags: list[str], code: str,
) -> None:
    other = package.parent / "other"
    other.write_bytes((POSTMARK + MESSAGE) * 2)
    classified = after_classification(monkeypatch, lambda: os.replace(other, package / "mbox"))
    assert cli.main(["convert", "Foo.mbox", "--json", *flags]) == 1
    result = json.loads(capsys.readouterr().out)
    assert [failure["error_code"] for failure in result["failures"]] == [code]
    assert result["summary"]["written"] == 0 and not list(package.parent.rglob("*.md"))
    assert len(classified) == 1


def swap(path: Path, target: Path | None) -> None:
    """Move ``path`` away and put a link to ``target``, or a fresh directory, in its place."""
    path.rename(path.with_name(f"{path.name}-moved"))
    if target is None:
        path.mkdir()
    else:
        path.symlink_to(target, target_is_directory=target.is_dir())


@pytest.mark.parametrize("output", [[], ["--output", "out", "--report"]], ids=["beside", "output"])
@pytest.mark.parametrize("name", [
    pytest.param("external.emlx", marks=needs_symlinks), pytest.param("external", marks=needs_symlinks), None,
])
def test_a_replaced_plain_directory_is_never_a_deletion_source(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    name: str | None, output: list[str],
) -> None:
    source = workdir / "plain.mbox"
    source.mkdir()
    (source / "a.eml").write_bytes(MESSAGE)
    (workdir / "external").mkdir()
    (workdir / "external" / "other.eml").write_bytes(MESSAGE)
    (workdir / "external.emlx").write_bytes(EMLX)

    def replace() -> None:
        swap(source, None if name is None else workdir / name)
        if name is None:
            (source / "other.eml").write_bytes(MESSAGE)

    after_classification(monkeypatch, replace)
    assert cli.main(["convert", "plain.mbox", "--delete-eml", "--json", *output]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and json.loads(captured.err)["error_code"] == "input_unusable"
    assert (workdir / "external.emlx").read_bytes() == EMLX
    assert (workdir / "external" / "other.eml").read_bytes() == MESSAGE
    assert name is not None or (source / "other.eml").read_bytes() == MESSAGE
    assert (workdir / "plain.mbox-moved" / "a.eml").read_bytes() == MESSAGE
    assert not list(workdir.rglob("*.md"))


@BOTH_OUTPUTS
@pytest.mark.parametrize("when", ["classified", "pinned"])
@pytest.mark.parametrize("kind", [pytest.param("link", marks=needs_symlinks), "directory"])
def test_a_replaced_store_is_refused(
    store: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    kind: str, when: str, dir_fd: bool,
) -> None:
    monkeypatch.setattr(apple_mail, "_USE_DIR_FD", dir_fd)
    other = store.parent / "other"
    other.mkdir()
    (other / "secret.emlx").write_bytes(EMLX)

    def replace() -> None:
        if kind == "link":
            swap(store, other)
        else:
            store.rename(store.parent / "moved")
            other.rename(store)

    if when == "classified":
        after_classification(monkeypatch, replace)
    else:
        real = apple_mail.convert_mail_store

        def convert(*args: Any, **kwargs: Any) -> Any:
            replace()
            return real(*args, **kwargs)

        monkeypatch.setattr(apple_mail, "convert_mail_store", convert)
    assert cli.main(["convert", "INBOX.mbox", "--output", "out", "--json"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and json.loads(captured.err)["error_code"] == "input_unusable"
    assert not list(store.parent.rglob("*.md"))


@pytest.mark.parametrize("flags", [["--delete-eml"], ["--output", "out"]])
def test_a_message_beside_an_unreadable_directory_is_not_converted(
    store: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], flags: list[str],
) -> None:
    (store / "1.emlx").write_bytes(EMLX)
    before = tree(store.parent)
    fail_scandir(monkeypatch, store / "Messages")
    assert cli.main(["convert", "INBOX.mbox", "--json", *flags]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and json.loads(captured.err)["error_code"] == "input_unusable"
    assert tree(store.parent) == before


@needs_symlinks
@BOTH_OUTPUTS
@pytest.mark.parametrize("when", ["pinned", "replacing"])
@pytest.mark.parametrize("fixture", ["store", "package", "package-resume"])
def test_a_report_is_not_published_through_a_late_swap(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    fixture: str, when: str, dir_fd: bool,
) -> None:
    monkeypatch.setattr(apple_mail, "_USE_DIR_FD", dir_fd)
    source: Path = request.getfixturevalue(fixture.removesuffix("-resume"))
    resume = ["--mbox-resume"] if fixture.endswith("-resume") else []
    (source / ".dead-letter-report.json").write_bytes(b"kept")
    before, out, swapped = tree(source), source.parent / "out", []

    def once() -> None:
        if not swapped:
            swapped.append(True)
            swap(out, source)

    real_pin, real_replace = apple_mail.StoreOutput.pin, os.replace
    arm = cli.build_report if fixture == "store" else mbox_cli._finish_report

    def pin(self: apple_mail.StoreOutput) -> None:
        real_pin(self)
        once()

    def replacing(*args: Any, **kwargs: Any) -> None:
        once()
        real_replace(*args, **kwargs)

    def armed(*args: Any, **kwargs: Any) -> Any:
        # Only the report's own pin and replacement come after this.
        if when == "pinned":
            monkeypatch.setattr(apple_mail.StoreOutput, "pin", pin)
        else:
            monkeypatch.setattr(os, "replace", replacing)
        return arm(*args, **kwargs)

    monkeypatch.setattr(*((cli, "build_report") if fixture == "store" else (mbox_cli, "_finish_report")), armed)
    assert cli.main(["convert", source.name, "--output", "out", "--report", "--json", *resume]) == 1
    captured = capsys.readouterr()
    assert swapped and captured.out == "" and json.loads(captured.err)["error_code"] == "report_write_failed"
    assert tree(source) == before


@needs_symlinks
@BOTH_OUTPUTS
@pytest.mark.parametrize("fixture", ["store", "package"])
def test_a_report_does_not_replace_a_link(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    fixture: str, dir_fd: bool,
) -> None:
    monkeypatch.setattr(apple_mail, "_USE_DIR_FD", dir_fd)
    source: Path = request.getfixturevalue(fixture)
    out, target = source.parent / "out", source.parent / "target"
    out.mkdir()
    target.write_bytes(b"kept")
    (out / ".dead-letter-report.json").symlink_to(target)
    assert cli.main(["convert", source.name, "--output", "out", "--report", "--json"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and json.loads(captured.err)["error_code"] == "report_write_failed"
    assert target.read_bytes() == b"kept" and (out / ".dead-letter-report.json").is_symlink()
    assert not list(out.glob("*.tmp"))


@BOTH_OUTPUTS
def test_package_resume_keeps_earlier_reports(
    package: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], dir_fd: bool,
) -> None:
    monkeypatch.setattr(apple_mail, "_USE_DIR_FD", dir_fd)
    paths = [
        Path(succeed(capsys, "Foo.mbox", "--output", "out", "--report", "--mbox-resume")["report_path"])
        for _ in range(2)
    ]
    assert [path.name for path in paths] == [".dead-letter-report.json", ".dead-letter-report-2.json"]
    counts = [json.loads(path.read_text(encoding="utf-8"))["mbox_options"]["recovery_counts"] for path in paths]
    assert (counts[0]["new"], counts[1]["reused"]) == (3, 3)
    assert not list((package.parent / "out").glob("*.tmp"))


# Linked destinations and inputs -------------------------------------------


@needs_symlinks
@pytest.mark.parametrize("flags", [[], ["--mbox-resume"]], ids=["plain", "resume"])
def test_default_output_may_be_a_link(package: Path, capsys: pytest.CaptureFixture[str], flags: list[str]) -> None:
    external = package.parent / "external"
    external.mkdir()
    (package.parent / "Foo.markdown").symlink_to(external, target_is_directory=True)
    result = succeed(capsys, "Foo.mbox", "--report", *flags)
    assert result["output_root"] == str(external)
    assert result["report_path"] == str(external / ".dead-letter-report.json")
    assert len(list(external.glob("*.md"))) == 3


@needs_symlinks
@pytest.mark.parametrize("through", ["cli", "run_mbox"])
def test_interrupted_run_writes_no_report_into_the_package(
    package: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], through: str,
) -> None:
    (package.parent / "Foo.markdown").symlink_to(package, target_is_directory=True)
    before = tree(package)

    def interrupt(*_args: Any, **_kwargs: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(mbox_cli, "MboxLimits", interrupt)
    if through == "cli":
        assert cli.main(["convert", "Foo.mbox", "--report"]) == 1
    else:
        assert mbox_cli.run_mbox(package, output=None, options=ConvertOptions(report=True)) == 1
    assert "outside" in capsys.readouterr().err
    assert tree(package) == before


@needs_symlinks
def test_link_named_mbox_to_a_store_is_protected(store: Path, capsys: pytest.CaptureFixture[str]) -> None:
    other = store.rename(store.parent / "Other")
    store.symlink_to(other, target_is_directory=True)
    for argv, code in STORE_REFUSALS:
        _text, error = refuse(capsys, store.parent, "INBOX.mbox", *argv)
        assert error["error_code"] == code
    _text, error = refuse(capsys, store.parent, "INBOX.mbox", "--output", "Other/out")
    assert error["error_code"] == "apple_mail_output_inside_source"
    before = tree(other)
    assert succeed(capsys, "INBOX.mbox", "--output", "out")["summary"]["written"] == 2
    assert tree(other) == before


@needs_symlinks
def test_link_named_mbox_to_a_package(package: Path, capsys: pytest.CaptureFixture[str]) -> None:
    other = package.rename(package.parent / "Other")
    package.symlink_to(other, target_is_directory=True)
    _text, error = refuse(capsys, package.parent, "Foo.mbox", "--output", "Other/out")
    assert error["error_code"] == "apple_mail_output_inside_source"
    result = succeed(capsys, "Foo.mbox")
    assert result["output_root"] == str(package.parent / "Foo.markdown")
    [first, *_rest] = sorted((package.parent / "Foo.markdown").glob("*.md"))
    assert "archive: Foo.mbox\n" in first.read_text(encoding="utf-8")
