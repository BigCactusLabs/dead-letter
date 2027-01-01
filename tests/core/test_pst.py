"""Outlook ``.pst`` archives: admission, worker isolation, publication, and the native reader.

Conversions run in real worker processes. Most of them read ``tests/pst_archives.py``
archives through a stand-in for the native package; the last section needs the
package itself.
"""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
import yaml

from dead_letter import _pst_worker
from dead_letter.core import ConvertOptions, convert_dir, convert_pst, pst, pst_isolation
from dead_letter.core._cfb import CompoundBudget
from dead_letter.core.mbox_isolation import WorkerBudgets
from dead_letter.core.pst import (
    PstBackendUnavailableError, PstError, PstFormatError, PstResult, inspect_pst_header, is_mail_message_class,
    mirrored_folders,
)
from tests.core.test_msg import ICS, html_rtf, lzfu
from tests.pst_archives import SHIM, attachment, backend_loaded, header, install_shim, mail, write_archive
from tests.pst_writer import DELETED_ITEMS, EMPTY_PST, PstWriter

NATIVE = importlib.util.find_spec("dead_letter_pst") is not None
CANARY = "canary-4711"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path.resolve()


@pytest.fixture
def shim(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return install_shim(root, monkeypatch)


@pytest.fixture(autouse=True)
def never_in_this_process() -> Any:
    assert not backend_loaded()
    yield
    assert not backend_loaded()


@pytest.fixture
def no_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a worker was started")

    monkeypatch.setattr(subprocess, "Popen", refuse)


def files(directory: Path) -> list[str]:
    return sorted(path.relative_to(directory).as_posix() for path in directory.rglob("*") if path.is_file())


def note(path: Path | None) -> tuple[dict[str, Any], str]:
    assert path is not None
    _empty, head, body = path.read_text(encoding="utf-8").split("---\n", 2)
    return yaml.safe_load(head), body


def one(root: Path, message: dict[str, Any], **options: Any) -> tuple[dict[str, Any], str, PstResult]:
    """Convert an archive with this one message."""
    result = convert_pst(write_archive(root / "one.pst", [(["Inbox"], message)]), output=root / "one", **options)
    assert result.success and result.converted == 1, result
    return *note(result.items[0].output), result


def trap(root: Path, kind: str, **fields: Any) -> dict[str, Any]:
    return {"kind": kind, "log": str(root / "traps.log"), **fields}


# Admission ------------------------------------------------------------------------


@pytest.mark.parametrize(("raw", "expected"), [
    (header(version=14), "ansi"), (header(version=15, crypt=0), "ansi"), (header(version=23), "unicode"),
    (header(crypt=2), "unicode"),
    (header(version=36), "ost_unsupported"), (header(version=21), "ost_unsupported"),
    (header(client=b"SO"), "ost_unsupported"), (header(version=36, client=b"SO"), "ost_unsupported"),
    (header(crypt=0x10), "ost_unsupported"), (header(version=36)[:12], "ost_unsupported"),
    (header(magic=b"!BDM"), "pst_invalid_format"), (header(client=b"AB"), "pst_invalid_format"),
    (b"", "pst_invalid_format"), (header()[:11], "pst_invalid_format"), (header()[:513], "pst_invalid_format"),
    (b"From: a@example.test\n\nHello", "pst_invalid_format"),
    (header(version=19), "pst_unsupported_version"), (header(version=0), "pst_unsupported_version"),
    (header(crypt=3), "pst_unsupported_encryption"),
])
def test_header(raw: bytes, expected: str, root: Path) -> None:
    path = root / "mail.pst"
    path.write_bytes(raw)
    if expected in ("ansi", "unicode"):
        assert inspect_pst_header(raw) == inspect_pst_header(path) == expected
        return
    for source in (raw, path):
        with pytest.raises(PstFormatError) as caught:
            inspect_pst_header(source)
        assert caught.value.code == expected


def test_the_header_of_a_real_archive() -> None:
    assert inspect_pst_header(EMPTY_PST) == "unicode"


@pytest.mark.parametrize("name", ["cache.ost", "CACHE.OST", "cache.pst"])
def test_ost_is_refused_before_the_backend_and_any_worker(
    name: str, root: Path, monkeypatch: pytest.MonkeyPatch, no_worker: None,
) -> None:
    def refuse() -> None:
        raise AssertionError("the backend was looked up")

    monkeypatch.setattr(pst, "_require_pst_backend", refuse)
    monkeypatch.setattr(pst_isolation, "_require_pst_backend", refuse)
    # By the suffix even with the header of an archive, and by the header whatever the suffix.
    (root / name).write_bytes(header(version=36) if name.endswith("pst") else header())
    with pytest.raises(PstFormatError, match="offline Exchange caches") as caught:
        convert_pst(root / name, output=root / "out")
    assert caught.value.code == "ost_unsupported" and not (root / "out").exists()


def test_a_link_to_an_ost_file_is_refused(root: Path) -> None:
    (root / "cache.ost").write_bytes(header())
    (root / "mail.pst").symlink_to(root / "cache.ost")
    with pytest.raises(PstFormatError) as caught:
        convert_pst(root / "mail.pst")
    assert caught.value.code == "ost_unsupported"


def test_without_the_backend(root: Path, monkeypatch: pytest.MonkeyPatch, no_worker: None) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, package=None: None)
    archive = write_archive(root / "mail.pst", [([], mail())])
    with pytest.raises(PstBackendUnavailableError, match=r"dead-letter-pst.*uv pip install") as caught:
        convert_pst(archive)
    assert caught.value.code == "pst_backend_unavailable"
    assert os.listdir(root) == ["mail.pst"]


def test_a_backend_that_only_the_parent_finds(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (root / "shim").mkdir()
    (root / "shim" / "dead_letter_pst.py").write_text("raise ImportError('no native library')\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(root / "shim"))
    monkeypatch.setattr(pst_isolation, "_worker_command", _with_path(root / "shim"))
    result = convert_pst(write_archive(root / "mail.pst", [([], mail())]))
    assert (result.success, result.error_code, result.items) == (False, "pst_backend_unavailable", [])


def _with_path(directory: Path) -> Any:
    real = pst_isolation._worker_command

    def command(mode: str, request: Path, *budget_args: str) -> list[str]:
        executable, *flags, script, mode, name = real(mode, request)
        code = (
            "import runpy, sys; sys.path.insert(0, sys.argv[1]); sys.argv = sys.argv[2:]; "
            "runpy.run_path(sys.argv[0], run_name='__main__')"
        )
        return [executable, *flags, "-c", code, str(directory), script, mode, name, *budget_args]

    return command


@pytest.mark.parametrize("options", [
    {"timeout_seconds": 0}, {"timeout_seconds": float("nan")}, {"workers": 0}, {"workers": 33}, {"workers": "many"},
    {"max_items": 0}, {"batch_size": 0}, {"batch_size": 257}, {"budgets": WorkerBudgets(cpu_seconds=0)},
])
def test_invalid_limits(options: dict[str, Any], root: Path, shim: Path, no_worker: None) -> None:
    with pytest.raises(ValueError) as caught:
        convert_pst(write_archive(root / "mail.pst", [([], mail())]), **options)
    assert "mbox" not in str(caught.value).lower()


def test_delete_is_refused(root: Path, shim: Path, no_worker: None) -> None:
    archive = write_archive(root / "mail.pst", [([], mail())])
    with pytest.raises(PstError) as caught:
        convert_pst(archive, options=ConvertOptions(delete_eml=True))
    assert caught.value.code == "delete_eml_unsupported" and archive.exists()


@pytest.mark.parametrize("output", ["mail.pst", "mail.pst/notes", "link", "link/notes"])
def test_output_in_the_archive_is_refused(output: str, root: Path, shim: Path, no_worker: None) -> None:
    archive = write_archive(root / "mail.pst", [([], mail())])
    (root / "link").symlink_to(archive)
    before = archive.read_bytes()
    with pytest.raises(PstError) as caught:
        convert_pst(archive, output=root / output)
    assert caught.value.code in ("pst_output_inside_source", "pst_output_unusable")
    assert archive.read_bytes() == before


def test_output_that_is_a_file_is_refused(root: Path, shim: Path) -> None:
    (root / "file").write_text("keep", encoding="utf-8")
    with pytest.raises(PstError) as caught:
        convert_pst(write_archive(root / "mail.pst", [([], mail())]), output=root / "file")
    assert caught.value.code == "pst_output_unusable" and (root / "file").read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("make", [
    lambda path: path.mkdir(),
    pytest.param(lambda path: os.mkfifo(path), marks=pytest.mark.skipif(os.name == "nt", reason="POSIX")),
    lambda path: None,
])
def test_a_source_that_is_no_file(make: Any, root: Path, shim: Path) -> None:
    make(root / "mail.pst")
    with pytest.raises(OSError):
        convert_pst(root / "mail.pst")


def test_a_directory_run_leaves_archives_out(root: Path, shim: Path, no_worker: None) -> None:
    write_archive(root / "mail.pst", [([], mail())])
    (root / "cache.ost").write_bytes(header(version=36))
    assert convert_dir(root, output=root / "out") == [] and not (root / "out").exists()


# Folders --------------------------------------------------------------------------


def test_folders_are_mirrored(root: Path, shim: Path) -> None:
    archive = write_archive(root / "mail.pst", [
        ([], mail("Top")), (["Inbox"], mail("One")), (["Inbox", "Projekte ä"], mail("Two")),
    ], folders=[[], ["Inbox"], ["Inbox", "Projekte ä"], ["Empty"]])
    before = archive.read_bytes()
    os.chmod(archive, 0o400)
    result = convert_pst(archive)
    assert result.success and (result.format, result.store_name) == ("unicode", "Test store")
    assert result.output == root / "mail.markdown"
    # An empty folder leaves no directory.
    assert files(result.output) == ["Inbox/Projekte ä/two-200044.md", "Inbox/one-200024.md", "top-200004.md"]
    assert archive.read_bytes() == before and stat.S_IMODE(archive.stat().st_mode) == 0o400
    head, body = note(result.items[2].output)
    assert head["source"] == result.items[2].source == "mail.pst#message-00200044"
    assert head["source_pst"] == {
        "archive": "mail.pst", "folder": "Inbox/Projekte ä", "message_class": "IPM.Note", "node_id": 0x200044,
    }
    assert (head["subject"], head["sender"], body) == ("Two", "ann@example.test", "\nBody text\n")


HOSTILE = [
    ["../../evil"], ["..", "..", "evil"], ["."], ["/etc"], ["C:\\Windows"], ["CON"], ["nul.txt"], ["a\x00b"], [""],
    ["   "], [".git"], ["Same"], ["SAME"], ["same "], ["e\u0301"], ["\u00e9"], ["x" * 500], ["tail."],
    [*(["deep" * 20] * 12)],
]


def test_folder_names_are_safe_and_unique(root: Path, shim: Path) -> None:
    result = convert_pst(
        write_archive(root / "mail.pst", [(names, mail(f"M{index}")) for index, names in enumerate(HOSTILE)]),
        output=root / "a" / "b" / "out",
    )
    assert result.success and result.converted == len(HOSTILE)
    assert files(root / "a") == [f"b/out/{name}" for name in files(result.output)] and not (root / "evil").exists()
    directories = {item.output.parent for item in result.items if item.output is not None}
    assert len(directories) == len(HOSTILE)
    assert len({str(path).casefold() for path in directories}) == len(HOSTILE)
    for directory in directories:
        for part in directory.relative_to(result.output).parts:
            assert part and not part.startswith(".") and part == part.strip(" .") and len(os.fsencode(part)) <= 255
            assert part.split(".")[0].upper() not in ("CON", "NUL") and not set(part) & set('\\/:\x00')


def test_mirrored_folders_without_a_parent_entry() -> None:
    assert mirrored_folders([(1, ()), (2, ("A", "B")), (3, ("A", "B")), (4, ("A/B",))]) == [
        (), ("A", "B"), ("A", "B-3"), ("A_B",),
    ]


def test_a_link_in_the_output_is_not_followed(root: Path, shim: Path) -> None:
    (root / "elsewhere").mkdir()
    (root / "out").mkdir()
    (root / "out" / "Inbox").symlink_to(root / "elsewhere")
    archive = write_archive(root / "mail.pst", [(["Inbox"], mail()), (["Sent"], mail())])
    result = convert_pst(archive, output=root / "out")
    assert [(item.success, item.error_code) for item in result.items] == [(False, "pst_publish_failed"), (True, None)]
    assert files(root / "elsewhere") == []


def test_a_second_run_keeps_the_first_notes(root: Path, shim: Path) -> None:
    archive = write_archive(root / "mail.pst", [(["Inbox"], mail())])
    first, second = convert_pst(archive), convert_pst(archive)
    assert first.success and second.success and first.items[0].output != second.items[0].output
    assert len(files(first.output)) == 2


# Mail -----------------------------------------------------------------------------


def test_recipients_dates_and_thread(root: Path, shim: Path) -> None:
    head, _body, _result = one(root, mail(
        "\x01\x05RE: Plan", submit_time=134_000_000_000_000_000, message_id="<1@example.test>",
        in_reply_to="<0@example.test>", references="<0@example.test>",
        recipients=[
            {"kind": 1, "name": "Bob", "address_type": "EX", "address": "/o=x", "smtp_address": "bob@example.test"},
            {"kind": 2, "name": b"J\xfcrgen", "address_type": "SMTP", "address": "j@example.test", "smtp_address": ""},
        ],
    ), options=ConvertOptions(include_all_headers=True))
    assert head["subject"] == "RE: Plan" and str(head["date"]).startswith("2025-08-")
    assert "bob@example.test" in str(head) and "Jürgen" in str(head) and "<0@example.test>" in str(head)


def test_html_body(root: Path, shim: Path) -> None:
    page = b'<html><body><p>Hello <b>w\xc3\xb6rld</b></p><script>x()</script><div style="display:none">hid</div></body></html>'
    _head, body, _result = one(root, mail(html_body=page), options=ConvertOptions(strip_hidden_text=True))
    assert body.strip() == "Hello **wörld**"


def test_rtf_with_html_and_hidden_text(root: Path, shim: Path) -> None:
    rtf = html_rtf(
        rb"{\*\htmltag64 <p>}\htmlrtf {\htmlrtf0 Shown text{\v secret words}\htmlrtf }\htmlrtf0 {\*\htmltag72 </p>}"
    )
    _head, body, _result = one(root, mail(body=None, rtf_compressed=lzfu(rtf)))
    assert "Shown text" in body and "secret" not in body


def test_code_page_of_plain_text(root: Path, shim: Path) -> None:
    head, body, _result = one(root, mail(b"Gr\xfc\xdfe", None, text_body=b"Sch\xf6n\x00", sender_name=b"J\xf6rg"))  # type: ignore[arg-type]
    assert (head["subject"], body.strip()) == ("Grüße", "Schön")


def test_attachments_in_a_bundle(root: Path, shim: Path) -> None:
    message = mail(attachments=[
        attachment("report.pdf", b"%PDF"), attachment("../../up.txt", b"up"), attachment("report.pdf", b"again"),
        attachment("", b"unnamed", mime_tag="image/png"),
    ])
    _head, _body, result = one(root, message, bundle=True)
    written = files(result.output)
    assert written[0].startswith("Inbox/hello-200004/") and len(written) == 5
    assert all(name.startswith(("Inbox/hello-200004/attachments/", "Inbox/hello-200004/message.md")) for name in written)
    contents = {path.read_bytes() for path in (result.output / "Inbox/hello-200004/attachments").iterdir()}
    assert contents == {b"%PDF", b"up", b"again", b"unnamed"}
    head, _body, result = one(root, message)
    assert len(head["attachments"]) == 4 and not (result.output / "Inbox" / "attachments").exists()


@pytest.mark.parametrize("method", [0, 2, 3, 4, 6, 7, 99])
def test_references_and_objects_are_never_opened(method: int, root: Path, shim: Path) -> None:
    target = root / "secret.txt"
    target.write_text(CANARY, encoding="utf-8")
    message = mail(attachments=[
        attachment("secret.txt", CANARY.encode(), method=method, pathname=str(target), long_pathname=str(target)),
        attachment("kept.txt", b"kept"),
    ])
    _head, _body, result = one(root, message, bundle=True)
    contents = {path.name: path.read_bytes() for path in result.output.rglob("*") if path.is_file()}
    assert contents.pop("message.md").count(str(root).encode()) == 0
    assert contents == {"kept.txt": b"kept"} and CANARY not in repr(result)


def test_attached_messages(root: Path, shim: Path) -> None:
    inner = mail("Inner", "Inner text", attachments=[attachment("inner.txt")])
    message = mail(attachments=[attachment("Inner", None, method=5, embedded=inner)])
    _head, body, result = one(root, message)
    assert "Body text" in body and "Inner text" in body and "Inner" in body
    broken = mail(attachments=[attachment("Lost", None, method=5)])
    _head, _body, result = one(root, broken)
    assert result.items[0].diagnostics is not None
    assert "msg_part_unreadable" in json.dumps(result.items[0].diagnostics)


@pytest.mark.parametrize(("flag", "code"), [
    ("embedded_limit_exceeded", "msg_embedded_limit_exceeded"), ("budget_exceeded", "msg_budget_exceeded"),
    ("unreadable_parts", "msg_part_unreadable"),
])
def test_parts_that_the_reader_left_out_are_reported(flag: str, code: str, root: Path, shim: Path) -> None:
    _head, _body, result = one(root, mail(**{flag: True}))
    assert code in json.dumps(result.items[0].diagnostics)


def test_attached_messages_nest_up_to_the_limit() -> None:
    message = mail("Level 9")
    for level in range(8, -1, -1):
        message = mail(f"Level {level}", attachments=[attachment("x", None, method=5, embedded=message)])
    parsed = pst._pst_dict_to_mapi_message(message, CompoundBudget())
    depth, innermost = 0, parsed
    while innermost.embedded_messages:
        depth, innermost = depth + 1, innermost.embedded_messages[0]
    assert depth == 3 and "msg_embedded_limit_exceeded" in repr(innermost.defects)


def test_smime_goes_through_the_mime_parser(root: Path, shim: Path) -> None:
    entity = (
        b'Content-Type: multipart/signed; protocol="application/pkcs7-signature"; boundary="b"\r\n\r\n--b\r\n'
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nSigned t\xc3\xa9xt\r\n--b\r\n"
        b"Content-Type: application/pkcs7-signature; name=smime.p7s\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\nMIA=\r\n--b--\r\n"
    )
    head, body, _result = one(root, mail(
        body=None, message_class="IPM.Note.SMIME.MultipartSigned",
        attachments=[attachment("smime.p7m", entity, mime_tag="multipart/signed")],
    ))
    assert body.strip().startswith("Signed téxt") and head["attachments"] == ["smime.p7s"]


def test_invitations_keep_their_calendar(root: Path, shim: Path) -> None:
    head, _body, result = one(root, mail(
        "Invitation", message_class="IPM.Schedule.Meeting.Request",
        attachments=[attachment("invite.ics", ICS, mime_tag="text/calendar")],
    ))
    assert "Plänning session" in str(head["calendar"]) and result.skipped_non_mail.total == 0


@pytest.mark.parametrize(("name", "expected"), [
    ("IPM.Note", True), ("ipm.note.smime", True), ("", True), ("IPM.Post", True), ("REPORT.IPM.Note.NDR", True),
    ("IPM.Schedule.Meeting.Resp.Pos", True), ("IPM.Notebook", False), ("IPM", False), ("IPM.Appointment", False),
    ("IPM.Contact", False), ("IPM.Task", False), ("IPM.StickyNote", False), ("IPM.DistList", False),
    ("IPM.Activity", False), ("IPM.Configuration.X", False),
])
def test_mail_classes(name: str, expected: bool) -> None:
    assert is_mail_message_class(name) is expected


def test_items_that_are_not_mail_are_counted(root: Path, shim: Path) -> None:
    # Their contents are never asked for: reading one would end the worker.
    kinds = ["IPM.Appointment", "IPM.Contact", "IPM.Contact", "IPM.Task", "IPM.StickyNote", "IPM.DistList"]
    entries = [(["Other"], mail(message_class=kind, trap=trap(root, "exit139"))) for kind in kinds]
    result = convert_pst(write_archive(root / "mail.pst", [*entries, (["Inbox"], mail())]))
    assert result.success and result.converted == 1 and not (root / "traps.log").exists()
    assert result.skipped_non_mail.total == 6
    assert result.skipped_non_mail.by_class == {
        "IPM.Contact": 2, "IPM.Appointment": 1, "IPM.Task": 1, "IPM.StickyNote": 1, "IPM.DistList": 1,
    }


def test_the_list_of_skipped_classes_is_bounded(root: Path, shim: Path) -> None:
    entries = [([], mail(message_class=f"IPM.Custom.{number}")) for number in range(300)]
    skipped = convert_pst(write_archive(root / "mail.pst", entries)).skipped_non_mail
    assert skipped.total == sum(skipped.by_class.values()) == 300
    assert len(skipped.by_class) == 257 and skipped.by_class["(other)"] == 44


# Isolation ------------------------------------------------------------------------


@pytest.mark.parametrize("bundle", [False, True])
@pytest.mark.parametrize(("kind", "code"), [
    ("exit139", "pst_worker_crashed"),
    pytest.param("abort", "pst_worker_crashed", marks=pytest.mark.skipif(os.name == "nt", reason="POSIX signals")),
    pytest.param("segv", "pst_worker_crashed", marks=pytest.mark.skipif(os.name == "nt", reason="POSIX signals")),
    ("memory", "pst_worker_crashed"),
])
def test_a_crash_costs_one_item(kind: str, code: str, bundle: bool, root: Path, shim: Path) -> None:
    archive = write_archive(root / "mail.pst", [
        (["Inbox"], mail("First")), (["Inbox"], mail("Second", trap=trap(root, kind))), (["Inbox"], mail("Third")),
    ])
    result = convert_pst(archive, bundle=bundle)
    assert [(item.success, item.error_code) for item in result.items] == [(True, None), (False, code), (True, None)]
    assert (result.converted, result.failed, result.success, result.error_code) == (2, 1, False, None)
    suffix = "/message.md" if bundle else ".md"
    assert files(result.output) == [f"Inbox/first-200004{suffix}", f"Inbox/third-200044{suffix}"]
    assert result.items[1].output is None and result.items[1].diagnostics is None
    # Once in the batch and once alone, in two different processes that are not this one.
    workers = (root / "traps.log").read_text(encoding="utf-8").split()
    assert len(set(workers)) == 2 and str(os.getpid()) not in workers


def test_a_hanging_item_is_stopped(root: Path, shim: Path) -> None:
    archive = write_archive(root / "mail.pst", [
        ([], mail("First")), ([], mail("Second", trap=trap(root, "hang"))), ([], mail("Third")),
    ])
    result = convert_pst(archive, timeout_seconds=3)
    assert [item.error_code for item in result.items] == [None, "pst_message_timeout", None]
    assert files(result.output) == ["first-200004.md", "third-200044.md"]


@pytest.mark.parametrize(("kind", "code"), [("exit139", "pst_worker_crashed"), ("hang", "pst_enumerate_timeout")])
def test_a_listing_that_fails_ends_the_run(
    kind: str, code: str, root: Path, shim: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pst_isolation, "ENUMERATE_TIMEOUT_FACTOR", 1)
    result = convert_pst(write_archive(root / "mail.pst", [([], mail())], trap=trap(root, kind)), timeout_seconds=2)
    assert (result.success, result.error_code, result.items) == (False, code, []) and result.error
    assert not result.output.exists()


@pytest.mark.parametrize(("code", "expected"), [
    ("pst_unreadable", "pst_unreadable"), ("ost_unsupported", "ost_unsupported"),
    ("pst_invalid_format", "pst_invalid_format"), ("something /else", "pst_unreadable"),
])
def test_listing_errors_of_the_reader(code: str, expected: str, root: Path, shim: Path) -> None:
    result = convert_pst(write_archive(root / "mail.pst", [], trap=trap(root, "error", code=code)))
    assert result.error_code == expected and "else" not in (result.error or "")


@pytest.mark.parametrize(("code", "expected"), [
    ("pst_unreadable", "pst_message_unreadable"), ("pst_budget_exceeded", "pst_budget_exceeded"),
    (CANARY, "pst_message_unreadable"),
])
def test_item_errors_of_the_reader(code: str, expected: str, root: Path, shim: Path) -> None:
    result = convert_pst(write_archive(root / "mail.pst", [
        ([], mail("First", trap=trap(root, "error", code=code))), ([], mail("Second")),
    ]))
    assert [item.error_code for item in result.items] == [expected, None] and CANARY not in repr(result)
    # An error that the reader reports itself costs no second attempt.
    assert len((root / "traps.log").read_text(encoding="utf-8").split()) == 1


TAMPER_JSON = (
    "import json\nfile = workspace / 'receipt.json'\ndata = json.loads(file.read_text())\n"
    "if 'items' in data and 'folders' not in data:\n    {change}\n    file.write_text(json.dumps(data))\n"
)


@pytest.mark.parametrize("change", [
    "data['nonce'] = '0' * 32", "del data['nonce']", "data['schema_version'] = 2", "data['extra'] = 1",
    "data['items'][0]['node_id'] += 1", "data['items'] = []", "data['items'][0]['output'] = '/etc/passwd'",
    "data['items'][0]['success'] = 1", "data['items'][0]['subject'] = 'x' * 3000", "data['pad'] = 'x' * (1 << 20)",
    "data['items'][0].update(success=False, error_code='made_up')",
])
def test_a_tampered_receipt_is_refused(change: str, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_shim(root, monkeypatch, after=TAMPER_JSON.format(change=change))
    result = convert_pst(write_archive(root / "mail.pst", [([], mail())]))
    assert [item.error_code for item in result.items] == ["pst_worker_invalid_result"]
    assert files(result.output) == []


@pytest.mark.parametrize("change", [
    "data['nonce'] = '0' * 32", "data['format'] = 'other'", "data['items'][0][0] = -1", "data['items'][0][1] = 9",
    "data['items'] *= 2", "data['folders'][0] = [1]", "data['classes'] = [1]", "data['unreadable_folders'] = None",
    "data['store_name'] = 'x' * 600",
])
def test_a_tampered_listing_is_refused(change: str, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    after = TAMPER_JSON.replace("'items' in data and 'folders' not in data", "'folders' in data").format(change=change)
    install_shim(root, monkeypatch, after=after)
    result = convert_pst(write_archive(root / "mail.pst", [([], mail())]))
    assert (result.error_code, result.items) == ("pst_worker_invalid_result", [])


@pytest.mark.parametrize("change", [
    "(art / '0000.md').unlink()", "(art / '0000.md').unlink(); (art / '0000.md').symlink_to('/etc/hosts')",
    "(art / '0000.md').unlink(); (art / '0000.md').mkdir()",
])
def test_staged_files_must_be_plain_files(change: str, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    after = f"art = workspace / 'artifacts'\nif art.is_dir():\n    {change}\n"
    install_shim(root, monkeypatch, after=after)
    result = convert_pst(write_archive(root / "mail.pst", [([], mail())]))
    assert [item.error_code for item in result.items] == ["pst_worker_invalid_result"]
    assert files(result.output) == []


def test_an_archive_that_changes_ends_the_run(root: Path, shim: Path) -> None:
    archive = write_archive(root / "mail.pst", [([], mail("First")), ([], mail("Second", trap=trap(root, "touch")))])
    result = convert_pst(archive, batch_size=1)
    assert result.error_code == "pst_source_changed" and [item.success for item in result.items] == [True]
    assert files(result.output) == ["first-200004.md"]


def test_cancel(root: Path, shim: Path) -> None:
    cancel = threading.Event()
    seen: list[str] = []

    def on_item(item: pst.PstItemResult) -> None:
        seen.append(item.source)
        cancel.set()

    archive = write_archive(root / "mail.pst", [([], mail(f"M{number}")) for number in range(4)])
    result = convert_pst(archive, batch_size=1, cancel_event=cancel, on_item=on_item)
    assert (result.error_code, result.converted, len(seen)) == ("pst_cancelled", 1, 1)
    assert len(files(result.output)) == 1


@pytest.mark.parametrize("workers", [1, 3, "auto"])
def test_workers_keep_the_order(workers: int | str, root: Path, shim: Path) -> None:
    entries = [(["Inbox"], mail(f"M{number}", trap=trap(root, "exit139") if number == 5 else None)) for number in range(9)]
    result = convert_pst(write_archive(root / "mail.pst", entries), workers=workers, batch_size=2)
    assert [item.node_id for item in result.items] == [0x200004 + 0x20 * number for number in range(9)]
    assert [item.success for item in result.items] == [number != 5 for number in range(9)]
    assert len(files(result.output)) == 8


def test_no_workspace_is_left_behind(root: Path, shim: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    private = root / "tmp"
    private.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(private))
    result = convert_pst(write_archive(root / "mail.pst", [([], mail()), ([], mail(trap=trap(root, "exit139")))]))
    assert result.failed == 1 and list(private.iterdir()) == []


def test_dry_run_writes_nothing(root: Path, shim: Path) -> None:
    archive = write_archive(root / "mail.pst", [(["Inbox"], mail())])
    for bundle in (False, True):
        result = convert_pst(archive, options=ConvertOptions(dry_run=True), bundle=bundle)
        assert result.success and result.dry_run and result.items[0].output is None and result.converted == 1
    assert sorted(os.listdir(root)) == ["mail.pst", "shim"]


def test_max_items_and_a_truncated_listing(root: Path, shim: Path) -> None:
    entries = [([], mail(f"M{number}")) for number in range(3)]
    result = convert_pst(write_archive(root / "mail.pst", entries), max_items=2)
    assert (result.converted, result.truncated, result.success) == (2, True, True)
    result = convert_pst(write_archive(root / "mail.pst", entries, truncated=True, unreadable_folders=1))
    assert (result.converted, result.truncated, result.success) == (3, True, False)


@pytest.mark.skipif(os.name == "nt", reason="RLIMIT_FSIZE")
def test_an_output_budget(root: Path, shim: Path) -> None:
    entries = [([], mail("Big", "x" * (2 << 20))), ([], mail("Small"))]
    result = convert_pst(write_archive(root / "mail.pst", entries), budgets=WorkerBudgets(max_output_mib=1))
    assert [item.error_code for item in result.items] == ["pst_message_resource_limit", None]


def test_only_the_worker_names_the_native_package_in_an_import() -> None:
    package = Path(_pst_worker.__file__).parent
    importing = [
        path.name for path in package.rglob("*.py") if "import dead_letter_pst" in path.read_text(encoding="utf-8")
    ]
    assert importing == ["_pst_worker.py"] and "import" in SHIM


def test_the_worker_needs_a_known_mode(root: Path) -> None:
    for arguments in ([], ["convert"], ["other", "request.json"]):
        command = [sys.executable, "-I", "-B", str(Path(_pst_worker.__file__)), *arguments]
        assert subprocess.run(command, cwd=root, stdin=subprocess.DEVNULL, timeout=30).returncode != 0
    assert list(root.iterdir()) == []


# The native package ---------------------------------------------------------------

native = pytest.mark.skipif(not NATIVE, reason="dead_letter_pst is not installed")


@native
def test_native_empty_archive(root: Path) -> None:
    archive = root / "Empty.pst"
    archive.write_bytes(EMPTY_PST.read_bytes())
    result = convert_pst(archive)
    assert result.success and result.items == [] and result.skipped_non_mail.total == 0
    assert (result.format, result.store_name) == ("unicode", "Empty")
    assert archive.read_bytes() == EMPTY_PST.read_bytes()


@native
def test_native_damaged_archive(root: Path) -> None:
    raw = EMPTY_PST.read_bytes()
    for number, damaged in enumerate((raw[:600], raw[:0x8000], raw[:600] + bytes(len(raw) - 600))):
        archive = root / f"{number}.pst"
        archive.write_bytes(damaged)
        result = convert_pst(archive)
        assert not result.success and result.error_code in ("pst_unreadable", "pst_worker_crashed"), number


@native
def test_native_messages(root: Path) -> None:
    def text(subject: str, body: str, **fields: Any) -> dict[str, Any]:
        return {"fields": {"message_class": "IPM.Note", "subject": subject, "text_body": body, **fields},
                "recipients": [], "attachments": []}

    writer = PstWriter()
    inbox = writer.add_folder("Inbox")
    deepest = text("Deepest", "Deepest text")
    inner = text("Inner", "Inner text") | {"attachments": [
        {"method": 5, "display_name": "Deepest", "embedded": deepest},
    ]}
    target = root / "secret.txt"
    target.write_text(CANARY, encoding="utf-8")
    big = os.urandom(50_000)
    writer.add_message(
        inbox, {
            "message_class": "IPM.Note", "subject": "\x01\x05RE: Plan", "submit_time": 134_000_000_000_000_000,
            "sender_name": "Ann", "sender_address_type": "SMTP", "sender_address": "ann@example.test",
            "html_body": b"<p>" + b"Long <b>text</b>. " * 1000 + b"</p>",
        },
        recipients=[{"kind": 1, "name": "Bob", "smtp_address": "bob@example.test"}],
        attachments=[
            {"method": 1, "long_filename": "big.bin", "data": big, "size": len(big)},
            {"method": 1, "long_filename": "small.txt", "data": b"small", "size": 5},
            {"method": 2, "long_filename": "link.txt", "pathname": str(target)},
            {"method": 6, "display_name": "Sheet", "data": CANARY.encode()},
            {"method": 1, "row_method": 6, "display_name": "Liar", "data": CANARY.encode()},
            {"method": 5, "display_name": "Inner", "embedded": inner},
            {"method": 5, "display_name": "Beside", "embedded": text("Beside", "Beside text"), "outside": True},
        ],
    )
    rtf = html_rtf(rb"{\*\htmltag64 <p>}Shown{\v secret words}{\*\htmltag72 </p>}")
    writer.add_message(inbox, {"message_class": "IPM.Note", "subject": "Rtf", "rtf_compressed": lzfu(rtf)})
    writer.add_message(inbox, {"message_class": "IPM.Note", "text_body_8": b"Gr\xfc\xdfe", "codepage": 1252})
    writer.add_message(DELETED_ITEMS, {"message_class": "IPM.Contact", "subject": "Person"})
    for number in range(40):  # More nodes and blocks than one page of a tree holds.
        writer.add_message(DELETED_ITEMS, {"message_class": "IPM.Note", "subject": f"Old {number}", "text_body": "Old"})
    archive = writer.write(root / "mail.pst")

    result = convert_pst(archive, bundle=True, options=ConvertOptions(strip_hidden_text=True))
    assert result.success and result.converted == 43 and not result.truncated, result
    assert result.skipped_non_mail.by_class == {"IPM.Contact": 1}
    plan, rich, latin = [item for item in result.items if item.folder == "Inbox"]
    head, body = note(plan.output)
    assert head["subject"] == "RE: Plan" and head["sender"] == "ann@example.test"
    assert str(head["date"]).startswith("2025-08-")
    assert body.count("Long **text**.") == 1000
    assert all(words in body for words in ("Inner text", "Deepest text", "Beside text"))
    assert plan.output is not None and plan.output.parent.parent.name == "Inbox"
    written = {path.name: path.read_bytes() for path in (plan.output.parent / "attachments").iterdir()}
    assert written["big.bin"] == big and written["small.txt"] == b"small" and "link.txt" not in written
    assert all(CANARY.encode() not in data for data in written.values()) and CANARY not in body
    assert "msg_part_unreadable" not in json.dumps(plan.diagnostics)
    body = note(rich.output)[1]
    assert "Shown" in body and "secret" not in body
    assert note(latin.output)[1].strip() == "Grüße"
    assert {item.folder for item in result.items} == {"Inbox", "Deleted Items"}
