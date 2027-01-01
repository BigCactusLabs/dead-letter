"""``dead-letter convert`` on Outlook ``.pst`` archives, and the refusal of ``.ost`` files."""

from __future__ import annotations

import errno
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from watchfiles import Change

from dead_letter.backend import cli, pst_cli
from dead_letter.backend.watch import _EmlFilter
from dead_letter.core import pst
from tests.pst_archives import attachment, backend_loaded, header, install_shim, mail, write_archive
from tests.pst_writer import EMPTY_PST

ITEM = "inbox.pst#message-00200004"


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path.resolve()
    install_shim(root, monkeypatch)
    write_archive(root / "inbox.pst", [
        (["Inbox"], mail("Hello", attachments=[attachment("a.txt")])), (["Inbox", "Work"], mail("Second")),
        (["Calendar"], mail(message_class="IPM.Appointment")), (["People"], mail(message_class="IPM.Contact")),
        (["People"], mail(message_class="IPM.Contact")),
    ], folders=[[]])
    (root / "cache.ost").write_bytes(header(version=36))
    (root / "renamed.pst").write_bytes(header(version=36))
    (root / "mail.eml").write_bytes(b"From: a@example.com\nSubject: Eml\n\nBody text\n")
    monkeypatch.chdir(root)
    yield root
    assert not backend_loaded()


def _json(capsys: pytest.CaptureFixture[str], stream: str = "out") -> dict[str, Any]:
    captured = capsys.readouterr()
    assert (captured.err if stream == "out" else captured.out) == ""
    return json.loads(getattr(captured, stream))


def _files(directory: Path) -> list[str]:
    return sorted(path.relative_to(directory).as_posix() for path in directory.rglob("*") if path.is_file())


def _crash(root: Path) -> dict[str, Any]:
    return {"kind": "exit139", "log": str(root / "traps.log")}


@pytest.mark.parametrize("argv", [["convert", "inbox.pst"], ["inbox.pst"]])
def test_convert(workdir: Path, capsys: pytest.CaptureFixture[str], argv: list[str]) -> None:
    before = (workdir / "inbox.pst").read_bytes()
    assert cli.main(argv) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "PST: 2 converted, 0 errors, 3 non-mail items skipped (IPM.Contact: 2, IPM.Appointment: 1)\n"
    )
    assert _files(workdir / "inbox.markdown") == ["Inbox/Work/second-200024.md", "Inbox/hello-200004.md"]
    assert (workdir / "inbox.pst").read_bytes() == before


def test_the_suffix_has_no_case_and_links_count(workdir: Path) -> None:
    shutil.copy(workdir / "inbox.pst", workdir / "UPPER.PST")
    (workdir / "link").symlink_to("inbox.pst")
    assert cli.main(["convert", "UPPER.PST", "--output", "upper"]) == 0
    assert cli.main(["convert", "link", "--output", "linked"]) == 0
    assert _files(workdir / "upper") == _files(workdir / "linked") != []


def test_json(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["convert", "inbox.pst", "--output", "out", "--json", "--report", "--bundle"]) == 0
    result = _json(capsys)
    assert {key: result[key] for key in result if key != "items"} == {
        "schema_version": 1, "mode": "pst", "status": "succeeded", "error_code": None, "dry_run": False, "bundle": True,
        "preset": None, "input_path": str(workdir / "inbox.pst"), "output_root": str(workdir / "out"),
        "report_path": result["report_path"], "format": "unicode", "store_name": "Test store", "converted": 2,
        "failed": 0, "skipped_non_mail": {"total": 3, "by_class": {"IPM.Contact": 2, "IPM.Appointment": 1}},
        "truncated": False, "unreadable_folders": 0,
        "summary": {"total": 2, "written": 2, "skipped": 0, "errors": 0},
    }
    assert result["items"][0] == {
        "source": ITEM, "output": "Inbox/hello-200004/message.md", "node_id": 0x200004, "folder": "Inbox",
        "message_class": "IPM.Note", "success": True,
    }
    assert (workdir / "out" / "Inbox" / "hello-200004" / "attachments" / "a.txt").read_bytes() == b"data"
    report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
    assert Path(result["report_path"]).parent == workdir / "out"
    assert report["pst"]["skipped_non_mail"]["total"] == 3 and ITEM in json.dumps(report)


def test_an_item_that_fails(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write_archive(workdir / "bad.pst", [([], mail("One")), ([], mail("Secret", trap=_crash(workdir))), ([], mail("Three"))])
    assert cli.main(["convert", "bad.pst", "--json", "--report"]) == 1
    result = _json(capsys)
    assert (result["status"], result["converted"], result["failed"]) == ("completed_with_errors", 2, 1)
    assert [item.get("error_code") for item in result["items"]] == [None, "pst_worker_crashed", None]
    assert "Secret" not in json.dumps(result) and result["report_path"]
    assert len(_files(workdir / "bad.markdown")) == 3
    assert cli.main(["convert", "bad.pst", "--output", "text"]) == 1
    err = capsys.readouterr().err.splitlines()
    assert err[0].startswith("bad.pst#message-00200024: pst_worker_crashed: ")
    assert err[1] == "PST: 2 converted, 1 errors"


def test_a_listing_that_fails(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write_archive(workdir / "bad.pst", [([], mail())], trap=_crash(workdir))
    assert cli.main(["convert", "bad.pst", "--json"]) == 1
    error = _json(capsys, "err")
    assert (error["error_code"], error["stage"]) == ("pst_worker_crashed", "convert")
    assert cli.main(["convert", "bad.pst"]) == 1
    assert "bad.pst: pst_worker_crashed: " in capsys.readouterr().err
    assert not (workdir / "bad.markdown").exists()


@pytest.mark.parametrize("name", ["cache.ost", "CACHE.OST", "renamed.pst"])
@pytest.mark.parametrize("flags", [[], ["--report", "--bundle"]])
def test_ost_is_refused(
    name: str, flags: list[str], workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    (workdir / "CACHE.OST").write_bytes(header(version=36))
    monkeypatch.setattr(importlib.util, "find_spec", lambda *args, **kwargs: pytest.fail("looked for the backend"))
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: pytest.fail("started a worker"))
    before = sorted(os.listdir(workdir))
    assert cli.main(["convert", name, *flags]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and f"{name}: ost_unsupported: " in captured.err and ".pst or .msg" in captured.err
    assert cli.main(["convert", name, "--json", *flags]) == 1
    assert _json(capsys, "err")["error_code"] == "ost_unsupported"
    assert sorted(os.listdir(workdir)) == before


def test_missing_backend(workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pst, "is_pst_backend_available", lambda: False)
    assert cli.main(["convert", "inbox.pst"]) == 1
    err = capsys.readouterr().err
    assert "pst_backend_unavailable" in err and "uv pip install ./packages/dead-letter-pst" in err
    assert cli.main(["convert", "inbox.pst", "--json"]) == 1
    error = _json(capsys, "err")
    assert error["error_code"] == "pst_backend_unavailable" and "dead-letter-pst" in error["hint"]
    assert not (workdir / "inbox.markdown").exists()


@pytest.mark.parametrize(("flags", "code"), [
    (["--delete-eml"], "delete_eml_unsupported"), (["--mbox-resume"], "mbox_options_unsupported"),
    (["--mbox-member", "a.mbox"], "mbox_options_unsupported"), (["--mbox-bundles"], "mbox_options_unsupported"),
    (["--mbox-timeout", "5"], "mbox_options_unsupported"), (["--input-format", "maildir"], None),
    (["--pst-timeout", "0"], "pst_invalid_option"), (["--pst-cpu-seconds", "0"], "pst_invalid_option"),
    (["--pst-workers", "0"], "pst_invalid_option"), (["--pst-workers", "33"], "pst_invalid_option"),
    (["--output", "inbox.pst"], "pst_output_inside_source"), (["--output", "inbox.pst/x"], None),
])
def test_refused_options(
    flags: list[str], code: str | None, workdir: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    before = _files(workdir)
    assert cli.main(["convert", "inbox.pst", "--json", *flags]) == 1
    error = _json(capsys, "err")
    assert error["hint"] and (code is None or error["error_code"] == code)
    assert cli.main(["convert", "inbox.pst", *flags]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err
    assert _files(workdir) == before


def test_a_worker_count_that_is_no_number(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        cli.main(["convert", "inbox.pst", "--pst-workers", "many"])
    assert caught.value.code == 2 and "--pst-workers" in capsys.readouterr().err


def test_stdout_is_refused(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for name, words in (("inbox.pst", "--stdout supports only"), ("cache.ost", "ost_unsupported")):
        assert cli.main(["convert", name, "--stdout"]) == 1
        captured = capsys.readouterr()
        assert captured.out == "" and words in captured.err
    assert cli.main(["convert", "mail.eml", "--stdout", "--bundle"]) != 0
    assert "--bundle" in capsys.readouterr().err


@pytest.mark.parametrize("flags", [["--bundle"], ["--pst-timeout", "5"], ["--pst-workers", "2"]])
@pytest.mark.parametrize("name", ["mail.eml", "."])
def test_pst_options_need_an_archive(
    name: str, flags: list[str], workdir: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["convert", name, "--json", *flags]) == 1
    assert _json(capsys, "err")["error_code"] == "pst_options_unsupported"
    assert not (workdir / "eml.md").exists()


def test_options_reach_the_conversion(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write_archive(workdir / "html.pst", [([], mail(body=None, html_body=b'<p>Shown</p><p style="display:none">hid</p>'))])
    flags = ["--preset", "clean", "--pst-timeout", "20", "--pst-workers", "auto", "--dry-run", "--json"]
    assert cli.main(["convert", "html.pst", *flags]) == 0
    result = _json(capsys)
    assert (result["preset"], result["dry_run"], result["items"][0]["output"]) == ("clean", True, None)
    assert result["summary"] == {"total": 1, "written": 0, "skipped": 1, "errors": 0}
    assert not (workdir / "html.markdown").exists()
    assert cli.main(["convert", "html.pst", "--preset", "clean"]) == 0
    [name] = _files(workdir / "html.markdown")
    text = (workdir / "html.markdown" / name).read_text(encoding="utf-8")
    assert "Shown" in text and "hid" not in text


def test_a_truncated_archive_is_no_success(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write_archive(workdir / "part.pst", [([], mail())], truncated=True, unreadable_folders=2)
    assert cli.main(["convert", "part.pst"]) == 1
    err = capsys.readouterr().err
    assert "2 folders could not be read completely" in err and "stopped at the limit" in err


@pytest.mark.parametrize("name", ["inbox.pst", "cache.ost"])
def test_diagnostics_refuses_both(name: str, workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["diagnostics", name]) != 0
    captured = capsys.readouterr()
    assert captured.out == "" and ".pst or .ost" in captured.err


def test_directories_and_watch_leave_archives_out(workdir: Path) -> None:
    assert cli.main(["convert", ".", "--output", "out"]) == 0
    assert _files(workdir / "out") == ["eml.md"]
    assert not any(_EmlFilter()(Change.added, str(workdir / name)) for name in ("inbox.pst", "cache.ost"))


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_an_interrupt_reports_what_was_written(workdir: Path) -> None:
    write_archive(workdir / "slow.pst", [
        ([], mail("First")), *[([], mail("x", trap={"kind": "hang", "log": str(workdir / "hang.log")}))] * 40,
    ])
    code = (
        "import sys\nfrom pathlib import Path\nimport pytest\nfrom tests.pst_archives import install_shim\n"
        "from functools import partial\nfrom dead_letter.backend import cli, pst_cli\n"
        "install_shim(Path(sys.argv[1]), pytest.MonkeyPatch())\n"
        "pst_cli.PstRun = partial(pst_cli.PstRun, batch_size=1)\n"
        "sys.exit(cli.main(['convert', 'slow.pst', '--json', '--report', '--pst-timeout', '60']))\n"
    )
    environment = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[2])}
    process = subprocess.Popen(
        [sys.executable, "-B", "-c", code, str(workdir)], cwd=workdir, env=environment,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        deadline = time.monotonic() + 60
        while not (workdir / "hang.log").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        process.send_signal(signal.SIGINT)
        out, err = process.communicate(timeout=60)
    finally:
        process.kill()
    assert process.returncode == 130, err
    result = json.loads(out)
    assert (result["status"], result["converted"], result["output_root"]) == (
        "interrupted", 1, str(workdir / "slow.markdown"),
    )
    assert "first-200004.md" in _files(workdir / "slow.markdown") and result["report_path"]


def _with_convert(monkeypatch: pytest.MonkeyPatch, *, after: Any = None, interrupt_at: int | None = None) -> None:
    """Run ``after`` between the conversion and the report, or press Ctrl-C after so many items."""
    class Run(pst_cli.PstRun):
        def convert(self, on_item: Any = None) -> pst.PstResult:
            def seen(item: pst.PstItemResult) -> None:
                on_item(item)
                if len(self.result.items) == interrupt_at:
                    raise KeyboardInterrupt

            try:
                return super().convert(seen)
            finally:
                if after is not None:
                    after()

    monkeypatch.setattr(pst_cli, "PstRun", Run)


# Reports --------------------------------------------------------------------------

REPORT = ".dead-letter-report.json"


@pytest.mark.parametrize("flags", [["--report"], ["--dry-run", "--report"], ["--report", "--bundle"]])
@pytest.mark.parametrize("link", ["symlink", "hardlink", "report_symlink"])
def test_a_report_never_replaces_the_archive(
    link: str, flags: list[str], workdir: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    box = workdir / "box"
    box.mkdir()
    if link == "report_symlink":
        (workdir / "inbox.pst").rename(box / "mail.pst")
        (box / REPORT).symlink_to("mail.pst")
        target = box / "mail.pst"
    else:
        (workdir / "inbox.pst").rename(box / REPORT)
        if link == "symlink":
            (box / "mail.pst").symlink_to(REPORT)
        else:
            (box / "mail.pst").hardlink_to(box / REPORT)
        target = box / REPORT
    before, info = target.read_bytes(), target.stat()
    assert cli.main(["convert", "box/mail.pst", "--output", "box", "--json", *flags]) == 1
    assert _json(capsys, "err")["error_code"] == "report_write_failed"
    assert cli.main(["convert", "box/mail.pst", "--output", "box", *flags]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "mail.pst: report_write_failed: " in captured.err
    # It is refused before anything is converted.
    after = target.stat()
    assert sorted(os.listdir(box)) == [REPORT, "mail.pst"] and target.read_bytes() == before
    assert (after.st_ino, after.st_mtime_ns) == (info.st_ino, info.st_mtime_ns)
    # Without a report there is nothing to refuse.
    assert cli.main(["convert", "box/mail.pst", "--output", "box"]) == 0
    assert target.read_bytes() == before


@pytest.mark.parametrize("flags", [[], ["--dry-run"]])
def test_an_archive_that_gets_the_name_of_the_report_is_kept(
    flags: list[str], workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    (workdir / "out").mkdir()
    before = (workdir / "inbox.pst").read_bytes()
    _with_convert(monkeypatch, after=lambda: (workdir / "inbox.pst").rename(workdir / "out" / REPORT))
    assert cli.main(["convert", "inbox.pst", "--output", "out", "--report", "--json", *flags]) == 1
    assert _json(capsys, "err")["error_code"] == "report_write_failed"
    assert (workdir / "out" / REPORT).read_bytes() == before


@pytest.mark.parametrize("exists", [True, False])
@pytest.mark.parametrize("flags", [[], ["--dry-run"]])
def test_a_report_does_not_follow_a_replaced_output(
    flags: list[str], exists: bool, workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    elsewhere, out, moved = workdir / "elsewhere", workdir / "out", workdir / "moved"
    elsewhere.mkdir()
    if exists:
        out.mkdir()

    def replace() -> None:
        if out.exists():
            out.rename(moved)
        out.symlink_to(elsewhere)

    _with_convert(monkeypatch, after=replace)
    assert cli.main(["convert", "inbox.pst", "--output", "out", "--report", "--json", *flags]) == 1
    assert _json(capsys, "err")["error_code"] == "report_write_failed"
    assert os.listdir(elsewhere) == []
    if not flags:
        assert _files(moved) == ["Inbox/Work/second-200024.md", "Inbox/hello-200004.md"]


def test_a_report_does_not_go_to_another_directory_of_the_same_name(
    workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    def replace() -> None:
        (workdir / "out").rename(workdir / "moved")
        (workdir / "out").mkdir()

    _with_convert(monkeypatch, after=replace)
    assert cli.main(["convert", "inbox.pst", "--output", "out", "--report"]) == 1
    assert "report_write_failed" in capsys.readouterr().err and os.listdir(workdir / "out") == []


@pytest.fixture
def ansi(workdir: Path) -> Path:
    return write_archive(workdir / "ansi.pst", [
        ([], mail("First")), ([], mail("Second")), (["People"], mail(message_class="IPM.Contact")),
    ], version=14, store="Old store", truncated=True, unreadable_folders=3)


def test_an_interrupted_result_has_all_that_is_known(
    ansi: Path, workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _with_convert(monkeypatch, interrupt_at=1)
    assert cli.main(["convert", "ansi.pst", "--json", "--report"]) == 130
    result = _json(capsys)
    report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
    skipped = {"total": 1, "by_class": {"IPM.Contact": 1}}
    assert (result["status"], result["format"], result["store_name"]) == ("interrupted", "ansi", "Old store")
    assert (result["converted"], result["failed"], len(result["items"])) == (1, 0, 1)
    for found in (result, report["pst"]):
        assert (found["skipped_non_mail"], found["truncated"], found["unreadable_folders"]) == (skipped, True, 3)
        assert (found["format"], found["error_code"]) == ("ansi", None)
    assert cli.main(["convert", "ansi.pst", "--output", "text"]) == 130
    line = capsys.readouterr().err
    assert line.startswith("PST: 1 converted, 0 errors, 1 non-mail items skipped (IPM.Contact: 1), 3 folders")
    assert line.endswith("(interrupted)\n")


def test_an_interrupted_listing(ansi: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupt(*args: Any, **kwargs: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr("dead_letter.core.pst_isolation._run_request", interrupt)
    assert cli.main(["convert", "ansi.pst", "--json"]) == 130
    result = _json(capsys)
    assert (result["status"], result["format"], result["items"]) == ("interrupted", "ansi", [])


def test_an_interrupted_run_whose_report_fails(
    ansi: Path, workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _with_convert(monkeypatch, interrupt_at=1)

    def fail_report(self: Any, report: dict[str, Any]) -> Path:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr("dead_letter.core.pst_isolation.PstRun.write_report", fail_report)
    assert cli.main(["convert", "ansi.pst", "--json", "--report"]) == 130
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert json.loads(captured.err)["error_code"] == "report_write_failed"
    assert (result["status"], result["format"], result["report_path"]) == ("interrupted", "ansi", None)
    assert [item["output"] for item in result["items"]] == ["first-200004.md"]
    assert cli.main(["convert", "ansi.pst", "--report"]) == 130
    error, line = capsys.readouterr().err.splitlines()
    assert "report_write_failed" in error and line.endswith("(interrupted)")


def test_no_space_after_some_items(
    workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager

    from dead_letter.core import pst_isolation

    real, calls = pst_isolation._private_workspace, []

    @contextmanager
    def workspace(prefix: str) -> Any:
        calls.append(prefix)
        if len(calls) == 3:
            raise OSError(28, "No space left on device")
        with real(prefix) as name:
            yield name

    monkeypatch.setattr(pst_isolation, "_private_workspace", workspace)
    monkeypatch.setattr(pst_cli, "PstRun", partial(pst_cli.PstRun, batch_size=1))
    assert cli.main(["convert", "inbox.pst", "--json"]) == 1
    result = _json(capsys)
    assert (result["status"], result["error_code"], result["converted"]) == ("failed", "pst_storage_error", 1)
    assert [item["output"] for item in result["items"]] == _files(workdir / "inbox.markdown")


@pytest.mark.skipif(importlib.util.find_spec("dead_letter_pst") is None, reason="dead_letter_pst is not installed")
def test_native_empty_archive(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    shutil.copy(EMPTY_PST, tmp_path / "Empty.pst")
    assert cli.main(["convert", str(tmp_path / "Empty.pst"), "--json"]) == 0
    result = _json(capsys)
    assert (result["store_name"], result["status"], result["items"]) == ("Empty", "succeeded", [])
