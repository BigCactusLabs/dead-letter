"""Outlook ``.pst`` archives: admission, worker isolation, publication, and the native reader.

Conversions run in real worker processes. Most of them read ``tests/pst_archives.py``
archives through a stand-in for the native package; the last section needs the
package itself.
"""

from __future__ import annotations

import errno
import importlib.util
import json
import os
import stat
import subprocess
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import yaml

from dead_letter import _pst_worker
from dead_letter.core import ConvertOptions, _mime_source, convert_dir, convert_pst, pst, pst_isolation
from dead_letter.core._cfb import CompoundBudget
from dead_letter.core.mbox_isolation import MboxCancelled, WorkerBudgets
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
    # A header that is cut off, also after the last byte that says anything.
    (header(version=14)[:462], "pst_invalid_format"), (header(version=15)[:511], "pst_invalid_format"),
    (header(version=14)[:512], "ansi"), (header(version=15)[:514], "ansi"),
    (header()[:512], "pst_invalid_format"), (header()[:514], "pst_invalid_format"),
    (header()[:520], "pst_invalid_format"), (header()[:563], "pst_invalid_format"), (header()[:564], "unicode"),
    (header(client=b"SO")[:10], "ost_unsupported"),
    (header(version=14, crypt=0x10)[:462], "ost_unsupported"),
    (header(crypt=0x10)[:514], "ost_unsupported"),
    (header(version=21)[:12], "ost_unsupported"),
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


def _after_the_header(monkeypatch: pytest.MonkeyPatch, change: Any) -> list[Path]:
    """Run ``change`` when the header of an archive has been read; return the paths that are opened."""
    real, opened = _mime_source._open_regular_file, []

    @contextmanager
    def open_regular_file(path: Path, **options: Any) -> Any:
        with real(path, **options) as found:
            opened.append(Path(path))
            yield found
        change()

    monkeypatch.setattr(_mime_source, "_open_regular_file", open_regular_file)
    return opened


def test_the_header_and_the_signature_are_of_one_open_file(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive = write_archive(root / "mail.pst", [([], mail())], version=14)
    (root / "link.pst").symlink_to(archive)
    before = archive.stat()
    replacement = root / "other"
    replacement.write_bytes(header(version=36))
    opened = _after_the_header(monkeypatch, lambda: os.replace(replacement, archive))
    signature = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
    assert pst._admit_pst(root / "link.pst") == (archive, "ansi", signature)
    assert opened == [archive] and archive.stat().st_ino != before.st_ino


@pytest.mark.parametrize("change", [
    lambda archive: (archive.with_name("new").write_bytes(header(version=36)), archive.with_name("new").replace(archive)),
    lambda archive: archive.write_bytes(header(version=36)), lambda archive: archive.unlink(),
])
def test_an_archive_that_is_replaced_after_its_header_was_read(
    change: Any, root: Path, shim: Path, monkeypatch: pytest.MonkeyPatch, no_worker: None,
) -> None:
    archive = write_archive(root / "mail.pst", [([], mail())])
    _after_the_header(monkeypatch, lambda: change(archive))
    monkeypatch.setattr(pst_isolation, "_require_pst_backend", lambda: pytest.fail("the backend was looked up"))
    with pytest.raises(PstError) as caught:
        convert_pst(archive, output=root / "out")
    assert caught.value.code == "pst_source_changed" and not (root / "out").exists()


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
    assert mirrored_folders([
        (1, None, ()), (2, None, ("A", "B")), (3, None, ("A", "B")), (4, None, ("A/B",)),
    ]) == [(), ("A", "B"), ("A", "B-3"), ("A_B",)]


def test_folders_with_the_same_name_keep_their_children_apart() -> None:
    assert mirrored_folders([
        (1, None, ()), (2, 1, ("A",)), (3, 2, ("A", "x")), (4, 1, ("A",)), (5, 4, ("A", "y")), (6, 4, ("A", "x")),
        (7, 5, ("A", "y", "z")), (8, 1, ("a",)), (9, 8, ("a", "x")),
    ]) == [
        (), ("A",), ("A", "x"), ("A-4",), ("A-4", "y"), ("A-4", "x"), ("A-4", "y", "z"), ("a-8",), ("a-8", "x"),
    ]
    # Below a path that is too long, the parent is still the parent.
    deep = mirrored_folders([(1, None, ()), *((n, n - 1, ("deep" * 20,) * (n - 1)) for n in range(2, 9))])
    assert deep[5] == ("folder-6",) and deep[6] == ("folder-6", "deep" * 20)
    for folders in ([(1, 2, ("A",)), (2, None, ())], [(1, None, ()), (1, 1, ("A",))], [(1, 1, ("A",))]):
        with pytest.raises(ValueError):
            mirrored_folders(folders)


def test_notes_of_folders_with_the_same_name(root: Path, shim: Path) -> None:
    tree = [(1, None, []), (2, 1, ["A"]), (3, 2, ["A", "x"]), (4, 1, ["A"]), (5, 4, ["A", "y"])]
    entries = [([], mail(f"M{index}")) for index in range(4)]
    result = convert_pst(write_archive(root / "mail.pst", entries, tree=tree, places=[2, 3, 4, 5]))
    assert result.success and files(result.output) == [
        "A-4/m2-200044.md", "A-4/y/m3-200064.md", "A/m0-200004.md", "A/x/m1-200024.md",
    ]
    assert [item.folder for item in result.items] == ["A", "A/x", "A", "A/y"]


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


@pytest.mark.parametrize("own", ["IPM.Contact", b"IPM.Contact\x00", " ipm.contact "])
@pytest.mark.parametrize("bundle", [False, True])
def test_the_class_of_the_item_itself_decides(own: str | bytes, bundle: bool, root: Path, shim: Path) -> None:
    # The folder has no class, one that cannot be read and the one of mail.
    entries = [
        ([], mail(CANARY, message_class=own)), ([], mail(CANARY, message_class=own)),
        ([], mail(CANARY, message_class=own)), ([], mail("Mail")), ([], mail("None", message_class=None)),
        ([], mail("Last", message_class="IPM.Appointment")),
    ]
    seen: list[int] = []
    result = convert_pst(
        write_archive(root / "mail.pst", entries, classes={0: "", 1: None, 2: "IPM.Note", 3: None, 4: ""}),
        bundle=bundle, on_item=lambda item: seen.append(item.node_id),
    )
    assert result.success and (result.converted, result.failed) == (2, 0)
    assert seen == [item.node_id for item in result.items] == [0x200064, 0x200084]
    name = {"IPM.Contact": "IPM.Contact", b"IPM.Contact\x00": "IPM.Contact", " ipm.contact ": "ipm.contact"}[own]
    assert result.skipped_non_mail.total == 4
    assert result.skipped_non_mail.by_class == {"IPM.Appointment": 1, name: 3}
    suffix = "/message.md" if bundle else ".md"
    assert files(result.output) == [f"mail-200064{suffix}", f"none-200084{suffix}"] and CANARY not in repr(result)


def test_the_list_of_skipped_classes_is_bounded(root: Path, shim: Path) -> None:
    entries = [([], mail(message_class=f"IPM.Custom.{number}")) for number in range(300)]
    skipped = convert_pst(write_archive(root / "mail.pst", entries)).skipped_non_mail
    assert skipped.total == sum(skipped.by_class.values()) == 300
    assert len(skipped.by_class) == 257 and skipped.by_class["(other)"] == 44
    skipped.add("IPM.Late")
    skipped.add("IPM.Custom.0")
    assert (skipped.total, len(skipped.by_class), skipped.by_class["(other)"]) == (302, 257, 45)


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
    # Not mail, but with another class, a file, an error or contents.
    "data['items'][0].update(success=False, subject='', diagnostics=None, skipped_non_mail='IPM.Note')",
    "data['items'][0].update(success=False, subject='', diagnostics=None, skipped_non_mail='')",
    "data['items'][0].update(success=False, subject='', diagnostics=None, skipped_non_mail='IPM.Task' * 99)",
    "data['items'][0].update(skipped_non_mail='IPM.Task')",
    "data['items'][0].update(success=False, subject='x', diagnostics=None, skipped_non_mail='IPM.Task')",
    "data['items'][0].update(success=False, subject='', diagnostics=None, skipped_non_mail='IPM.Task', "
    "error_code='conversion_error')",
    "data['items'][0].update(success=False, subject='', diagnostics=None)",
])
def test_a_tampered_receipt_is_refused(change: str, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_shim(root, monkeypatch, after=TAMPER_JSON.format(change=change))
    result = convert_pst(write_archive(root / "mail.pst", [([], mail())]))
    assert [item.error_code for item in result.items] == ["pst_worker_invalid_result"]
    assert files(result.output) == []


@pytest.mark.parametrize(("name", "value"), [
    (name, value)
    for name in ("node_id", "success", "subject", "diagnostics", "error_code", "skipped_non_mail")
    for value in ("[]", "{}", "[1]", "{'a': []}", "0", "1.5", "True", "'x'")
    if (name, value) != ("skipped_non_mail", "'x'")  # A class like any other that is not mail.
])
def test_a_receipt_with_a_value_of_any_type(name: str, value: str, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One such item in a batch costs the batch only: each item gets a worker of its own."""
    change = (
        "if len(data['items']) > 1: data['items'][1].update("
        f"{{'success': False, 'subject': '', 'diagnostics': None, {name!r}: {value}}})"
    )
    install_shim(root, monkeypatch, after=TAMPER_JSON.format(change=change))
    result = convert_pst(write_archive(root / "mail.pst", [([], mail(f"M{number}")) for number in range(2)]))
    assert result.success and result.converted == 2 and result.skipped_non_mail.total == 0
    assert len(files(result.output)) == 2


@pytest.mark.parametrize("change", [
    "data['nonce'] = '0' * 32", "data['format'] = 'other'", "data['format'] = []", "data['classes'] = [[]]",
    "data['folders'][0][1] = 99", "data['folders'][0][1] = []", "data['folders'] *= 2", "data['folders'] = [[]]",
    "data['items'][0][2] = {}", "data['items'][0][0] = -1", "data['items'][0][1] = 9",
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


@pytest.mark.parametrize("at", [0, 1, 2])
def test_an_archive_that_is_replaced_between_two_items_of_a_batch(at: int, root: Path, shim: Path) -> None:
    archive = write_archive(root / "mail.pst", [([], mail(f"M{number}")) for number in range(3)])
    copy = root / "copy"
    copy.write_bytes(archive.read_bytes())
    seen: list[int] = []

    def on_item(item: pst.PstItemResult) -> None:
        if len(seen) == at:
            os.replace(copy, archive)
        seen.append(item.node_id)

    result = convert_pst(archive, on_item=on_item)
    # Also when it was the last item.
    assert result.error_code == "pst_source_changed" and not result.success
    assert len(seen) == len(result.items) == result.converted == len(files(result.output)) == at + 1


def _no_space() -> OSError:
    return OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), "/private/path")


@pytest.mark.parametrize("where", ["create", "write", "remove"])
@pytest.mark.parametrize("workers", [1, 2])
def test_no_space_for_a_worker_ends_the_run(
    where: str, workers: int, root: Path, shim: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    real, calls = pst_isolation._private_workspace, []

    @contextmanager
    def workspace(prefix: str) -> Any:
        calls.append(prefix)
        # The listing and two batches, or one round of them, are well.
        fails = len(calls) == 4
        if fails and where == "create":
            raise _no_space()
        with real(prefix) as name:
            if fails and where == "write":
                (Path(name) / "request.json").mkdir()
            yield name
        if fails and where == "remove":
            raise _no_space()

    monkeypatch.setattr(pst_isolation, "_private_workspace", workspace)
    private = root / "tmp"
    private.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(private))
    entries = [([], mail(f"M{number}")) for number in range(6)]
    result = convert_pst(write_archive(root / "mail.pst", entries), batch_size=1, workers=workers)
    assert (result.error_code, result.success) == ("pst_storage_error", False) and str(root) not in (result.error or "")
    # An item whose note is there is in the result, also if its workspace then fails.
    done = 3 if where == "remove" else 2
    assert len(result.items) == result.converted == len(files(result.output)) == done
    assert result.store_name == "Test store" and list(private.iterdir()) == []


def test_no_space_for_the_listing(root: Path, shim: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def workspace(prefix: str) -> Any:
        raise _no_space()

    monkeypatch.setattr(pst_isolation, "_private_workspace", workspace)
    result = convert_pst(write_archive(root / "mail.pst", [([], mail())]))
    assert (result.error_code, result.items) == ("pst_storage_error", []) and not result.output.exists()


@pytest.mark.parametrize(
    "error",
    [OSError(errno.ENOSPC, "mine"), RuntimeError("mine"), KeyboardInterrupt("mine"), MboxCancelled("mine")],
)
def test_what_the_callback_raises_is_raised(
    error: BaseException, root: Path, shim: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def on_item(item: pst.PstItemResult) -> None:
        raise error

    archive = write_archive(root / "mail.pst", [([], mail(f"M{number}")) for number in range(3)])
    real = pst_isolation._private_workspace

    @contextmanager
    def workspace(prefix: str) -> Any:
        with real(prefix) as name:
            yield name
        raise _no_space()

    for broken in (False, True):
        with pytest.raises(type(error), match="mine") as caught, pst_isolation.PstRun(archive) as run:
            if broken:  # An error while cleaning up does not hide it.
                monkeypatch.setattr(pst_isolation, "_workspace", _once_broken(pst_isolation._workspace))
            run.convert(on_item)
        assert caught.value is error
        assert run.result.converted == len(run.result.items) == 1 and run.result.store_name == "Test store"


def _once_broken(real: Any) -> Any:
    """A workspace of a batch that cannot be removed; that of the listing can."""
    calls: list[None] = []

    @contextmanager
    def workspace() -> Any:
        calls.append(None)
        number = len(calls)
        with real() as name:
            yield name
        if number > 1:
            raise pst_isolation._ArchiveFailure("pst_storage_error", "late")

    return workspace


@pytest.mark.skipif(os.name == "nt", reason="RLIMIT_CPU and RLIMIT_FSIZE")
def test_the_listing_gets_the_budgets_of_the_caller(root: Path, shim: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real, calls = pst_isolation._worker_command, []
    run_worker, timeouts = pst_isolation.mbox_isolation._run_worker, []

    def command(mode: str, request: Path, *budget_args: str) -> list[str]:
        calls.append((mode, [value for value in budget_args if not value.startswith("nonce=")]))
        return real(mode, request, *budget_args)

    def run(request: Path, timeout: float, *args: Any, **options: Any) -> int:
        timeouts.append(timeout)
        return run_worker(request, timeout, *args, **options)

    monkeypatch.setattr(pst_isolation, "_worker_command", command)
    monkeypatch.setattr(pst_isolation.mbox_isolation, "_run_worker", run)
    budgets = WorkerBudgets(cpu_seconds=17, max_output_mib=3)
    archive = write_archive(root / "mail.pst", [([], mail())])
    assert convert_pst(archive, budgets=budgets, timeout_seconds=20).success
    expected = list(budgets.worker_args())
    assert calls == [("enumerate", expected), ("convert", expected)]
    assert any("17" in value for value in expected) and len(expected) == 2
    # Only the time limit is another one.
    assert timeouts == [200, 20]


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


def _native_one(root: Path, attachments: list[dict[str, Any]], **options: Any) -> tuple[dict[str, bytes], dict[str, Any], str]:
    """The files, the front matter and the diagnostics of a message with these attachments."""
    writer = PstWriter()
    writer.add_message(DELETED_ITEMS, {"message_class": "IPM.Note", "subject": "Hi", "text_body": "Body"},
                       attachments=attachments)
    result = convert_pst(writer.write(root / "one.pst"), output=root / "out", bundle=True, **options)
    assert result.success and result.converted == 1, result
    output = result.items[0].output
    assert output is not None
    written = {path.name: path.read_bytes() for path in (output.parent / "attachments").glob("*")}
    return written, note(output)[0], json.dumps(result.items[0].diagnostics)


@native
@pytest.mark.parametrize(("row", "own"), [(1, 6), (6, 1), (5, 6), (5, 1), (1, 5), (2, 1), (1, 2)])
def test_native_methods_that_contradict_each_other(row: int, own: int, root: Path) -> None:
    liar: dict[str, Any] = {"method": own, "row_method": row, "display_name": "Liar"}
    if own == 5:
        liar["embedded"] = {
            "fields": {"message_class": "IPM.Note", "subject": CANARY, "text_body": CANARY}, "recipients": [],
            "attachments": [],
        }
    else:
        liar["data"] = CANARY.encode()
    written, head, diagnostics = _native_one(
        root, [liar, {"method": 1, "long_filename": "kept.txt", "data": b"kept", "size": 4}],
    )
    assert written == {"kept.txt": b"kept"} and "msg_part_unreadable" in diagnostics
    assert CANARY not in (root / "out").joinpath("Deleted Items", "hi-200004", "message.md").read_text(encoding="utf-8")
    assert head["attachments"] == ["kept.txt"]  # Reported as damaged, like such a file in a .msg.


@native
def test_native_sizes_of_attachments(root: Path) -> None:
    big = os.urandom(40_000)
    written, _head, diagnostics = _native_one(root, [
        {"method": 1, "long_filename": "absent.bin", "data": big}, {"method": 1, "long_filename": "one.bin", "data": big, "size": 1},
        {"method": 1, "long_filename": "empty.bin", "data": b"", "size": 0},
    ])
    assert written == {"absent.bin": big, "one.bin": big, "empty.bin": b""} and "msg_" not in diagnostics
    written, head, diagnostics = _native_one(
        root, [{"method": 1, "long_filename": "negative.bin", "data": big, "size": 0xFFFF_FFFF}],
    )
    assert written == {} and "msg_part_unreadable" in diagnostics and not head["attachments"]


@native
@pytest.mark.parametrize("method", [2, 3, 4, 6, 7])
def test_native_names_that_only_the_attachment_has(method: int, root: Path) -> None:
    written, head, diagnostics = _native_one(root, [{
        "method": method, "long_filename": "Budget.xls", "pathname": f"C:\\{CANARY}", "data": CANARY.encode(),
        "own_only": ["long_filename"],
    }])
    assert written == {} and head["attachments"] == ["Budget.xls"] and "msg_part_unreadable" not in diagnostics
    assert CANARY not in str(head) + diagnostics


@native
def test_native_class_of_the_item_itself(root: Path) -> None:
    writer = PstWriter()
    person = {"message_class": "IPM.Contact", "subject": CANARY, "text_body": CANARY}
    for listed in ({}, {"message_class": "IPM.Note"}, {"message_class": ""}):
        writer.add_message(DELETED_ITEMS, person, listed=listed)
    writer.add_message(DELETED_ITEMS, {"subject": "No class", "text_body": "Body"})
    result = convert_pst(writer.write(root / "mail.pst"))
    assert result.success and result.converted == 1 and result.skipped_non_mail.by_class == {"IPM.Contact": 3}
    assert files(result.output) == ["Deleted Items/no-class-200064.md"]


def test_late_non_mail_skip_does_not_consume_max_items(root: Path, shim: Path) -> None:
    """P-R2-4: late non-mail classification skips without consuming caller max_items."""
    contact = {**mail("Contact", message_class="IPM.Contact"), "listed_class": None}
    first_mail = mail("First mail")
    second_mail = mail("Second mail")

    two = write_archive(root / "two.pst", [([], contact), ([], first_mail)])
    result = convert_pst(two, output=root / "out-two", max_items=1)
    assert result.success and result.converted == 1 and not result.truncated
    assert result.skipped_non_mail.by_class == {"IPM.Contact": 1}
    assert [item.subject for item in result.items] == ["First mail"]

    three = write_archive(root / "three.pst", [([], contact), ([], first_mail), ([], second_mail)])
    result = convert_pst(three, output=root / "out-three", max_items=1)
    assert result.success and result.converted == 1 and result.truncated
    assert result.skipped_non_mail.by_class == {"IPM.Contact": 1}
    assert [item.subject for item in result.items] == ["First mail"]


def test_malformed_extracted_message_class_is_unreadable(root: Path, shim: Path) -> None:
    """P-R2-8: non-text message_class from native extraction fails as pst_message_unreadable."""
    with pytest.raises(ValueError, match="text"):
        pst.extracted_message_class({"message_class": 7})
    bad = {**mail("Bad class"), "message_class": 7, "listed_class": ""}
    archive = write_archive(root / "bad-class.pst", [([], bad)])
    result = convert_pst(archive, output=root / "out-bad")
    assert not result.success and result.converted == 0 and result.failed == 1
    assert [item.error_code for item in result.items] == ["pst_message_unreadable"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX SIGINT delivery test")
def test_sigint_during_publication_records_published_item(
    root: Path, shim: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P-R2-6: SIGINT arriving immediately after writing a note still records it in result."""
    import signal

    real_publish = pst_isolation._publish

    def interrupt_after_publish(*args: Any, **kwargs: Any) -> Path:
        published = real_publish(*args, **kwargs)
        os.kill(os.getpid(), signal.SIGINT)
        return published

    monkeypatch.setattr(pst_isolation, "_publish", interrupt_after_publish)
    archive = write_archive(root / "sigint.pst", [([], mail("First")), ([], mail("Second"))])
    with pytest.raises(KeyboardInterrupt), pst_isolation.PstRun(archive, output=root / "out") as run:
        run.convert()
    assert run.result.converted == len(run.result.items) == 1
    assert run.result.items[0].output is not None and run.result.items[0].output.is_file()
    assert files(root / "out") == ["first-200004.md"]
