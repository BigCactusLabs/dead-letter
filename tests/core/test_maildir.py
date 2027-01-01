"""``convert_maildir``: discovery, names and flags, safe output, and hostile mailboxes."""

from __future__ import annotations

import bz2
import errno
import gzip
import json
import lzma
import os
import shutil
import stat
import subprocess
import sys
from collections.abc import Generator
from pathlib import Path, PureWindowsPath
from typing import Any, cast

import pytest
import yaml

from dead_letter.core import ConvertOptions, ConvertResult, convert_dir, convert_maildir, iter_convert_dir, iter_convert_maildir, maildir
from dead_letter.core._pipeline import _is_plain_child_name
from dead_letter.core.maildir import (
    COMPRESSED_MESSAGE_CODE,
    COMPRESSED_MESSAGE_ERROR,
    _folder_segments,
    _output_parts,
    detect_maildir,
    is_maildir,
    parse_maildir_filename,
)

# Windows cannot store ":" in a name, so mail clients there write ";" for it.
SEP = ";" if sys.platform == "win32" else ":"
TAG = "\U000e0041\U000e0042"
RLO = "\u202e"

both_modes = pytest.mark.usefixtures("dir_fd_mode")
posix_names = pytest.mark.skipif(sys.platform == "win32", reason="needs names that Windows rejects")
posix_renames = pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot move a directory with an open file")


def _raw(subject: str = "Hello there", body: str = "Body text") -> bytes:
    return (
        f"From: a@example.com\nSubject: {subject}\nDate: Thu, 05 Mar 2026 10:20:00 +0000\n\n{body}\n"
    ).encode()


def _make(path: Path, *, tmp: bool = True) -> Path:
    for name in ("cur", "new", "tmp") if tmp else ("cur", "new"):
        (path / name).mkdir(parents=True)
    return path


def _put(path: Path, raw: bytes | None = None) -> Path:
    path.write_bytes(_raw() if raw is None else raw)
    return path


def _symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError:
        pytest.skip("symlinks are unavailable")


def _tree(directory: Path) -> list[str]:
    return sorted(path.relative_to(directory).as_posix() for path in directory.rglob("*"))


def _files(directory: Path) -> list[str]:
    return sorted(path.relative_to(directory).as_posix() for path in directory.rglob("*") if path.is_file())


def _front_matter(result: ConvertResult) -> dict[str, Any]:
    assert result.success and result.output is not None, result.error
    return yaml.safe_load(result.output.read_text(encoding="utf-8").split("---\n")[1])


def _start(*args: Any, **kwargs: Any) -> Generator[ConvertResult, None, None]:
    return cast("Generator[ConvertResult, None, None]", iter_convert_maildir(*args, **kwargs))


@pytest.fixture
def box(tmp_path: Path) -> Path:
    return _make(tmp_path.resolve() / "Mail")


@pytest.fixture(params=["dir-fd", "by-path"])
def dir_fd_mode(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run a test through open directories and as on a platform without them."""
    if request.param == "by-path":
        monkeypatch.setattr(maildir, "_USE_DIR_FD", False)
    elif not maildir._USE_DIR_FD:
        pytest.skip("needs dir_fd support")


# --- detection -------------------------------------------------------------


@pytest.mark.parametrize("tmp", [True, False])
def test_is_maildir(tmp_path: Path, tmp: bool) -> None:
    root = _make(tmp_path / "Mail", tmp=tmp)
    assert is_maildir(root) and is_maildir(str(root))


@pytest.mark.parametrize("missing", ["cur", "new"])
def test_is_maildir_needs_both_directories(box: Path, missing: str) -> None:
    (box / missing).rmdir()
    assert not is_maildir(box)
    (box / missing).write_bytes(b"")
    assert not is_maildir(box)


@pytest.mark.parametrize("linked", ["cur", "new"])
def test_is_maildir_rejects_symlinked_directories(box: Path, tmp_path: Path, linked: str) -> None:
    (box / linked).rmdir()
    (tmp_path / "elsewhere").mkdir()
    _symlink(box / linked, tmp_path / "elsewhere")
    assert not is_maildir(box)


def test_is_maildir_rejects_junctions(box: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "is_junction", lambda self: self.name == "new")
    assert not is_maildir(box)


def test_detect_maildir_raises_what_leaves_the_answer_open(box: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original = Path.lstat
    code = errno.EIO

    def lstat(self: Path) -> os.stat_result:
        if self == box / "new":
            raise OSError(code, os.strerror(code), str(self))
        return original(self)

    monkeypatch.setattr(Path, "lstat", lstat)
    for code in (errno.EIO, errno.EACCES, errno.ELOOP):
        with pytest.raises(OSError, match="new"):
            detect_maildir(box)
        with pytest.raises(OSError, match="new"):
            convert_maildir(box)
        assert is_maildir(box) is False
    for code in (errno.ENOENT, errno.ENOTDIR):
        assert detect_maildir(box) is False


def test_detect_maildir_on_other_paths(box: Path, tmp_path: Path) -> None:
    _symlink(tmp_path / "loop", tmp_path / "loop")
    assert detect_maildir(box)
    for path in (tmp_path, tmp_path / "missing", _put(tmp_path / "file"), tmp_path / "loop"):
        assert detect_maildir(path) is False


def test_is_maildir_on_unusable_paths(tmp_path: Path) -> None:
    _symlink(tmp_path / "loop", tmp_path / "loop")
    for path in (tmp_path / "missing", _put(tmp_path / "file"), tmp_path / "loop", "a\0b", tmp_path / ("x" * 5000)):
        assert is_maildir(path) is False


# --- arguments -------------------------------------------------------------


@pytest.mark.parametrize("function", [convert_maildir, iter_convert_maildir])
def test_bad_arguments_raise_at_the_call(box: Path, tmp_path: Path, function: Any) -> None:
    with pytest.raises(FileNotFoundError):
        function(tmp_path / "missing")
    with pytest.raises(ValueError, match="Expected a Maildir directory: "):
        function(_put(tmp_path / "file"))
    with pytest.raises(ValueError, match="containing cur/ and new/"):
        function(tmp_path)
    for dry_run in (True, False):
        with pytest.raises(ValueError, match="^--delete-eml is not supported for Maildir; the mailbox is always preserved$"):
            function(box, options=ConvertOptions(delete_eml=True, dry_run=dry_run))
    assert not (tmp_path / "Mail.markdown").exists()


def test_output_must_be_a_directory_outside_the_source(box: Path, tmp_path: Path) -> None:
    for inside in (box, box / "notes", box / "cur", tmp_path / "x" / ".." / "Mail" / "deep" / "er"):
        with pytest.raises(ValueError, match="outside the source Maildir"):
            iter_convert_maildir(box, output=inside)
    with pytest.raises(ValueError, match="must be a directory: "):
        iter_convert_maildir(box, output=_put(tmp_path / "file"))
    assert _tree(box) == ["cur", "new", "tmp"]


def test_output_through_a_link_or_other_case_is_still_inside(box: Path, tmp_path: Path) -> None:
    other_case = box.parent / "MAIL"
    if other_case.exists():
        with pytest.raises(ValueError, match="outside the source Maildir"):
            iter_convert_maildir(box, output=other_case / "notes")
    _symlink(tmp_path / "link", box)
    with pytest.raises(ValueError, match="outside the source Maildir"):
        iter_convert_maildir(box, output=tmp_path / "link" / "notes")


def test_other_case_is_inside_without_inode_numbers(box: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original = os.stat

    def zero_inode(*args: Any, **kwargs: Any) -> os.stat_result:
        info = list(original(*args, **kwargs))
        info[1] = 0
        return os.stat_result(info)

    with monkeypatch.context() as patched:
        patched.setattr(os, "stat", zero_inode)
        found = [
            maildir.is_inside_maildir(box.parent / name, box)
            for name in ("MAIL", "MAIL/notes", "Mail/notes", "Mail.markdown", "Mailbox/notes", "")
        ]
    assert found == [True, True, True, False, False, False]


@both_modes
@pytest.mark.parametrize("target", ["elsewhere", "Mail/cur"])
def test_linked_output_folder_is_refused(box: Path, tmp_path: Path, target: str) -> None:
    _put(box / "cur" / "1", _raw("Root"))
    _put(_make(box / ".Sent") / "cur" / "1")
    _put(_make(box / ".Work.Deep") / "cur" / "1")
    (tmp_path / "elsewhere").mkdir()
    out = tmp_path / "out"
    (out / "Work").mkdir(parents=True)
    _symlink(out / "Sent", tmp_path / target)
    _symlink(out / "Work" / "Deep", tmp_path / target)
    before = _tree(box)
    root, sent, deep = convert_maildir(box, output=out)
    assert root.success and not sent.success and not deep.success
    assert _tree(tmp_path / "elsewhere") == [] and _tree(box) == before


@both_modes
@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("target", ["Mail/new", "elsewhere"])
def test_output_replaced_by_a_link_during_the_run(box: Path, tmp_path: Path, existing: bool, target: str) -> None:
    for name in "abc":
        _put(box / "cur" / name, _raw(name))
    (tmp_path / "elsewhere").mkdir()
    out = tmp_path / "out"
    if existing:
        out.mkdir()
    before = _tree(box)
    results = _start(box, output=out)
    assert next(results).success
    out.rename(tmp_path / "moved")
    _symlink(out, tmp_path / target)
    assert not next(results).success
    out.unlink()
    (tmp_path / "moved").rename(out)
    assert next(results).success  # The pinned directory is back.
    assert _tree(box) == before and _tree(tmp_path / "elsewhere") == [] and _files(out) == ["a.md", "c.md"]


@both_modes
def test_output_replaced_before_the_first_message(box: Path, tmp_path: Path) -> None:
    _put(box / "cur" / "1")
    before = _tree(box)
    out = tmp_path / "out"
    out.mkdir()
    replaced = _start(box, output=out)
    linked = _start(box, output=tmp_path / "late")
    out.rename(tmp_path / "moved")
    out.mkdir()
    _symlink(tmp_path / "late", box / "new")
    result, = replaced
    assert not result.success and "replaced during the conversion" in (result.error or "")
    assert not next(linked).success
    assert _tree(box) == before and _tree(out) == [] and _tree(tmp_path / "moved") == []


@both_modes
@pytest.mark.parametrize("code", [errno.EIO, errno.EACCES, errno.ENOTDIR])
@pytest.mark.parametrize("dry_run", [True, False])
def test_output_that_cannot_be_inspected_at_the_call_is_refused(
    box: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, dry_run: bool,
) -> None:
    _put(box / "cur" / "1")
    out = tmp_path.resolve() / "out"
    out.mkdir()
    original = maildir._lstat
    failures = [code]

    def lstat(path: Path, dir_fd: int | None) -> os.stat_result:
        if path == out and failures:
            error = failures.pop()
            raise OSError(error, os.strerror(error), str(path))
        return original(path, dir_fd)

    monkeypatch.setattr(maildir, "_lstat", lstat)
    with pytest.raises(OSError) as caught:
        iter_convert_maildir(box, output=out, options=ConvertOptions(dry_run=dry_run))
    assert caught.value.errno == code and failures == [] and _tree(out) == []


@pytest.mark.parametrize("kind", ["file", "link", "junction"])
def test_output_that_is_not_a_real_directory_is_never_left_unpinned(
    box: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    out = tmp_path.resolve() / "out"
    if kind == "file":
        _put(out)
    elif kind == "link":
        (tmp_path / "elsewhere").mkdir()
        _symlink(out, tmp_path / "elsewhere")
    else:
        out.mkdir()
        monkeypatch.setattr(Path, "is_junction", lambda self: self == out)
    with pytest.raises(NotADirectoryError):
        maildir.PinnedOutput(out, box).pin(create=False)


@both_modes
def test_missing_output_is_pinned_by_the_first_note(box: Path, tmp_path: Path) -> None:
    _put(box / "cur" / "1")
    out = tmp_path.resolve() / "deep" / "out"
    for dry_run in (True, False):
        output = maildir.PinnedOutput(out, box)
        output.pin(create=False)
        results = maildir._iter_convert_maildir(box, options=ConvertOptions(dry_run=dry_run), pinned_output=output)
        assert output._pinned is None and not out.parent.exists()
        assert [result.success for result in results] == [True]
        assert (output._pinned is None) is dry_run and out.exists() is not dry_run


def test_pinned_output_of_another_maildir_is_refused(box: Path, tmp_path: Path) -> None:
    output = maildir.PinnedOutput(tmp_path.resolve() / "out", _make(tmp_path.resolve() / "Other"))
    with pytest.raises(ValueError, match="another Maildir"):
        maildir._iter_convert_maildir(box, pinned_output=output)


@both_modes
def test_note_created_meanwhile_does_not_lead_to_the_name_of_a_folder(
    box: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _put(box / "cur" / "1", _raw("Project"))
    _put(_make(box / "project-2.md") / "cur" / "1", _raw("In folder"))
    original_open, original_path_open = os.open, Path.open
    refused: list[str] = []

    def refuse_once(name: str) -> None:
        if name == "project.md" and not refused:
            refused.append(name)
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), name)

    def open_at(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if flags & os.O_EXCL:
            refuse_once(os.path.basename(path))
        return original_open(path, flags, *args, **kwargs)

    def open_path(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if "x" in mode:
            refuse_once(self.name)
        return original_path_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(os, "open", open_at)
    monkeypatch.setattr(Path, "open", open_path)
    results = convert_maildir(box, output=tmp_path / "out")
    assert refused == ["project.md"] and [result.error for result in results] == [None, None]
    assert _files(tmp_path / "out") == ["project-2.md/in-folder.md", "project-3.md"]


@both_modes
def test_note_does_not_take_the_name_of_a_folder(box: Path, tmp_path: Path) -> None:
    for name in "abc":
        _put(box / "cur" / name, _raw("Project"))
    _put(_make(box / "Project.md") / "cur" / "1", _raw("In folder"))
    _put(_make(box / "project-3.md" / "Sub.md") / "cur" / "1", _raw("Deep"))
    _put(_make(box / "project-3.md") / "cur" / "1", _raw("Sub"))
    results = convert_maildir(box, output=tmp_path / "out")
    assert [result.error for result in results] == [None] * 6
    assert _files(tmp_path / "out") == sorted([
        "project-2.md", "project-4.md", "project-5.md", "Project.md/in-folder.md",
        "project-3.md/sub-2.md", "project-3.md/Sub.md/deep.md",
    ])


# --- conversion ------------------------------------------------------------


@both_modes
def test_basic_conversion(box: Path) -> None:
    _put(box / "cur" / f"1.host{SEP}2,S", _raw("Read"))
    _put(box / "new" / "2.host", _raw("Unread"))
    _put(box / "tmp" / "3.host", _raw("Partial"))
    for name in ("dovecot-uidlist", "dovecot.index.log", "maildirsize", "subscriptions", "stray.eml"):
        _put(box / name)
    for name in (".DS_Store", "._1.host", ".hidden"):
        _put(box / "cur" / name)
        _put(box / "new" / name)
    (box / "cur" / "directory").mkdir()
    _put(box / "cur" / "directory" / "nested")
    before = _files(box)

    results = convert_maildir(box)
    out = box.parent / "Mail.markdown"
    assert [(r.success, r.subject, r.source, r.output) for r in results] == [
        (True, "Read", box / "cur" / f"1.host{SEP}2,S", out / "read.md"),
        (True, "Unread", box / "new" / "2.host", out / "unread.md"),
    ]
    assert _tree(out) == ["read.md", "unread.md"] and _files(box) == before
    front = _front_matter(results[0])
    assert front["source"] == "1.host"
    assert front["source_maildir"] == {"folder": "", "subdir": "cur", "flags": ["seen"], "keywords": []}
    assert list(front["source_maildir"]) == ["folder", "subdir", "flags", "keywords"]
    assert _front_matter(results[1])["source_maildir"] == {"folder": "", "subdir": "new", "flags": [], "keywords": []}


@both_modes
def test_folder_layouts_are_mirrored(box: Path, tmp_path: Path) -> None:
    layouts = {
        "": ("", "root.md"),
        ".Sent": ("Sent", "Sent/sent.md"),
        ".Work.Projects": ("Work/Projects", "Work/Projects/projects.md"),
        ".Work..Weird": ("Work/Weird", "Work/Weird/weird.md"),
        ".Work.2026.Q1": ("Work/2026/Q1", "Work/2026/Q1/q1.md"),
        "Archive/2025": ("Archive/2025", "Archive/2025/archived.md"),
        "Archive/v1.2": ("Archive/v1.2", "Archive/v1.2/version.md"),
        "Group/.Sub.A": ("Group/Sub/A", "Group/Sub/A/hybrid.md"),
        ".Top/.Sub": ("Top/Sub", "Top/Sub/nested.md"),
    }
    if sys.platform != "win32":
        layouts["..."] = ("...", "folder/dots.md")
    for folder, (_display, note) in layouts.items():
        if folder:
            _make(box / folder)
        _put(box / folder / "cur" / "1.host", _raw(Path(note).stem))
    # Not Maildir folders, or inside one: never searched.
    _put(_make(box / "cur" / "inner") / "cur" / "x")
    _put(_make(box / "tmp" / "inner") / "cur" / "x")
    (box / "incomplete" / "cur").mkdir(parents=True)
    _put(box / "incomplete" / "cur" / "x")

    results = convert_maildir(box, output=tmp_path / "out")
    assert all(result.success for result in results), [result.error for result in results]
    folders = sorted(tuple(Path(folder).parts) for folder in layouts)
    assert [result.source.parent.parent.relative_to(box).parts for result in results] == folders
    assert _files(tmp_path / "out") == sorted(note for _display, note in layouts.values())
    for result, parts in zip(results, folders, strict=True):
        display, note = layouts["/".join(parts)]
        assert _front_matter(result)["source_maildir"]["folder"] == display
        assert result.output == (tmp_path / "out" / note).resolve()


@pytest.mark.parametrize(
    ("rel_parts", "expected"),
    [
        ((), ()),
        ((".Sent",), ("Sent",)),
        (("..foo",), ("foo",)),
        (("...",), ("folder",)),
        (("   ",), ("folder",)),
        ((".CON.nul.COM1.Com1.txt",), ("_CON", "_nul", "_COM1", "_Com1", "txt")),
        (("aux.mail",), ("_aux.mail",)),
        (('a<>:"|?*b',), ("a_______b",)),
        ((f"a{RLO}b{TAG}c\nd\u2028e",), ("a_b__c_d_e",)),
        (("a\u200bb",), ("ab",)),
        (("\u200b",), ("folder",)),
        ((" trailing. . ",), ("trailing",)),
        (("C:evil",), ("evil",)),
        (("a\\..\\b",), ("b",)),
        (("\\\\host\\share",), ("share",)),
        (("a\udc80b",), ("a_b",)),
        (("x" * 255,), ("x" * 240,)),
        (("é" * 127,), ("é" * 120,)),
    ],
)
def test_output_folder_names_are_safe(rel_parts: tuple[str, ...], expected: tuple[str, ...]) -> None:
    parts = _output_parts(rel_parts, _folder_segments(rel_parts))
    assert parts == expected
    for part in parts:
        assert _is_plain_child_name(part) and len(part.encode("utf-8")) <= 240
        assert PureWindowsPath(part).parts == (part,) and not part.endswith((".", " "))


@posix_names
def test_hostile_folder_names_stay_inside_the_output(box: Path, tmp_path: Path) -> None:
    names = ["..\\..\\evil", ".CON", "C:\\x", "a\nb", f"{RLO}gpj", "....", " ", ".a.b." + "y" * 245]
    for name in names:
        _put(_make(box / name) / "new" / "1")
    out = tmp_path / "deep" / "out"
    results = convert_maildir(box, output=out)
    assert [result.success for result in results] == [True] * len(names)
    assert all(result.output is not None and result.output.is_relative_to(out.resolve()) for result in results)
    assert sorted(path.name for path in tmp_path.iterdir()) == ["Mail", "deep"]
    assert [path.name for path in (tmp_path / "deep").iterdir()] == ["out"]
    # Folders whose names reduce to the same one share a directory without overwriting.
    assert len(_files(out)) == len(names)


@both_modes
def test_output_above_the_maildir_cannot_lead_back_into_it(box: Path) -> None:
    _put(_make(box / ".Mail") / "cur" / "1")
    _put(box / "cur" / "2")
    before = _tree(box)
    for dry_run in (True, False):
        root, nested = convert_maildir(box, output=box.parent, options=ConvertOptions(dry_run=dry_run))
        assert root.success and not nested.success
        assert "outside the source Maildir" in (nested.error or "")
    assert _tree(box) == before


# --- listing ---------------------------------------------------------------


@both_modes
def test_server_files_among_the_messages_are_skipped(box: Path) -> None:
    names = [
        "dovecot-uidlist", "dovecot-keywords", "dovecot-uidvalidity", "dovecot-uidvalidity.5f0c1a2b",
        "dovecot.index", "dovecot.index.log", "dovecot.index.log.2", "dovecot.index.cache", "dovecot.index.pvt",
        "dovecot.index.pvt.log", "dovecot.list.index", "dovecot.list.index.log", "dovecot.mailbox.log",
        "maildirsize", "subscriptions", "courierimapuiddb", "courierimapacl", "courierpop3dsizelist",
    ]
    for name in names:
        _put(box / "cur" / name)
        _put(box / "new" / name)
    kept = [_put(box / "cur" / "dovecot.host"), _put(box / "new" / "maildirsize.host")]
    assert [result.source for result in convert_maildir(box)] == kept


@both_modes
@pytest.mark.parametrize("separator", [pytest.param(":", marks=posix_names), ";", "!"])
def test_messages_named_almost_like_server_files_are_kept(box: Path, separator: str) -> None:
    names = [
        "dovecot-uidvalidity.host", "dovecot-uidvalidityExample", "dovecot.index.host", "dovecot.index.logger",
        "dovecot.list.index.host", "dovecot.list.indexer", "dovecot.mailbox.log.host",
    ]
    kept = [_put(box / "cur" / f"{name}{separator}2,S") for name in names]
    kept.append(_put(box / "cur" / f"dovecot.list.indexer.2{separator}2,F"))
    # A server file name with an info marker is a message too.
    kept.append(_put(box / "cur" / f"dovecot.index.log{separator}2,S"))
    found = [result.source for result in convert_maildir(box, options=ConvertOptions(dry_run=True))]
    assert sorted(found) == sorted(kept)


@both_modes
@pytest.mark.parametrize("failing", ["new", "cur"])
def test_uninspectable_copy_hides_no_message_and_is_not_hidden(
    box: Path, monkeypatch: pytest.MonkeyPatch, failing: str,
) -> None:
    paths = {"new": _put(box / "new" / "x"), "cur": _put(box / "cur" / f"x{SEP}2,S")}
    original = maildir._lstat

    def lstat(path: Path, dir_fd: int | None) -> os.stat_result:
        if path == paths[failing]:
            raise OSError(errno.EIO, os.strerror(errno.EIO), path.name)
        return original(path, dir_fd)

    monkeypatch.setattr(maildir, "_lstat", lstat)
    readable, failed = convert_maildir(box)
    assert (readable.source, readable.success) == (paths["cur" if failing == "new" else "new"], True)
    assert (failed.source, failed.success) == (paths[failing], False)
    assert os.strerror(errno.EIO) in (failed.error or "")


@both_modes
def test_every_uninspectable_entry_is_a_failure_in_a_fixed_order(
    box: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for path in (box / "new" / "x", box / "cur" / f"x{SEP}2,", box / "cur" / f"x{SEP}2,S", box / "cur" / "y"):
        _put(path)
    original = maildir._lstat

    def lstat(path: Path, dir_fd: int | None) -> os.stat_result:
        if path.name.startswith("x"):
            raise OSError(errno.EIO, os.strerror(errno.EIO), path.name)
        return original(path, dir_fd)

    monkeypatch.setattr(maildir, "_lstat", lstat)
    names = maildir._entry_names
    for reverse in (False, True):
        monkeypatch.setattr(maildir, "_entry_names", lambda *args: sorted(names(*args), reverse=reverse))
        results = convert_maildir(box, options=ConvertOptions(dry_run=True))
        assert [(result.source.relative_to(box).as_posix(), result.success) for result in results] == [
            (f"cur/x{SEP}2,", False), (f"cur/x{SEP}2,S", False), ("new/x", False), ("cur/y", True),
        ]


@both_modes
def test_uninspectable_message_is_a_failure(box: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("a-eio", "b-denied", "c-vanished", "d-kept"):
        _put(box / "cur" / name)
    errors = {"a-eio": errno.EIO, "b-denied": errno.EACCES, "c-vanished": errno.ENOENT}
    original = maildir._lstat

    def lstat(path: Path, dir_fd: int | None) -> os.stat_result:
        if path.name in errors:
            raise OSError(errors[path.name], os.strerror(errors[path.name]), path.name)
        return original(path, dir_fd)

    monkeypatch.setattr(maildir, "_lstat", lstat)
    results = convert_maildir(box, options=ConvertOptions(dry_run=True))
    assert [(result.source, result.success) for result in results] == [
        (box / "cur" / "a-eio", False), (box / "cur" / "b-denied", False), (box / "cur" / "d-kept", True),
    ]
    assert os.strerror(errno.EIO) in (results[0].error or "")


def test_reserved_directories_in_another_case() -> None:
    reserved = {"cur": (1, 10), "new": (1, 11), "tmp": (1, 12)}
    assert maildir._is_reserved("TMP", (1, 12), reserved)
    assert not maildir._is_reserved("TMP", (1, 99), reserved)
    assert not maildir._is_reserved("TMP", (2, 12), reserved)
    assert maildir._is_reserved("tmp", (1, 99), {})
    # Without inode numbers only the name can tell.
    reserved = {"cur": (1, 0), "tmp": (1, 0)}
    assert maildir._is_reserved("TMP", (1, 0), reserved)
    assert not maildir._is_reserved("NEW", (1, 0), reserved)
    assert not maildir._is_reserved("Sent", (1, 0), reserved)
    # Nothing tells "TMP" from a "tmp" that could not be inspected.
    assert maildir._is_reserved("TMP", (1, 99), {}, {"tmp"})
    assert not maildir._is_reserved("Sent", (1, 99), {}, {"tmp"})


@both_modes
def test_upper_case_directories(tmp_path: Path) -> None:
    box = tmp_path.resolve() / "Mail"
    _put(_make(box / "TMP" / "Nested") / "cur" / "1")
    ignores_case = (box / "tmp").exists()
    _make(box, tmp=False)
    assert len(convert_maildir(box)) == (0 if ignores_case else 1)


@both_modes
@pytest.mark.parametrize("code", [errno.EIO, errno.EACCES])
def test_upper_case_tmp_is_not_searched_when_tmp_cannot_be_inspected(
    box: Path, monkeypatch: pytest.MonkeyPatch, code: int,
) -> None:
    (box / "tmp").rmdir()
    _put(_make(box / "TMP") / "cur" / "1", _raw("Unfinished"))
    own = _put(box / "cur" / "own")
    original = maildir._inspect_dir

    def inspect_dir(path: Path, dir_fd: int | None = None) -> Any:
        if path == box / "tmp":
            raise OSError(code, os.strerror(code), str(path))
        return original(path, dir_fd)

    monkeypatch.setattr(maildir, "_inspect_dir", inspect_dir)
    assert [folder.rel_parts for folder in maildir._find_folders(box)] == [()]
    assert [result.source for result in convert_maildir(box)] == [own]


# --- names, flags, duplicates and order ------------------------------------


@pytest.mark.parametrize(
    ("filename", "unique_name", "flags", "keywords"),
    [
        ("1.M2.host:2,S", "1.M2.host", ["seen"], []),
        ("1.M2.host;2,RS", "1.M2.host", ["replied", "seen"], []),
        ("1.M2.host!2,F", "1.M2.host", ["flagged"], []),
        ("m:2,TSRPFD", "m", ["draft", "flagged", "passed", "replied", "seen", "trashed"], []),
        ("m:2,SSS", "m", ["seen"], []),
        ("m:2,", "m", [], []),
        ("m:2,Sbaab", "m", ["seen"], ["a", "b"]),
        ("m:2,XYZ019-_é", "m", [], []),
        ("m:2,S,W=123", "m", ["seen"], []),
        ("m,S=100,W=102:2,F,abcT", "m,S=100,W=102", ["flagged"], []),
        ("m;2,F:2,S", "m", ["flagged"], []),
        ("m,S=1", "m,S=1", [], []),
        ("m:1,S", "m:1,S", [], []),
        ("m2,S", "m2,S", [], []),
        (":2,S", ":2,S", [], []),
        (":2,S:2,F", ":2,S:2,F", [], []),
        ("", "", [], []),
    ],
)
def test_parse_filename(filename: str, unique_name: str, flags: list[str], keywords: list[str]) -> None:
    name = parse_maildir_filename(filename)
    assert (name.unique_name, list(name.flags), list(name.keywords)) == (unique_name, flags, keywords)


@posix_names
def test_empty_unique_name_converts(box: Path) -> None:
    _put(box / "cur" / ":2,S")
    result, = convert_maildir(box)
    front = _front_matter(result)
    assert front["source"] == ":2,S" and front["source_maildir"]["flags"] == []


def test_duplicates_keep_one_copy(box: Path) -> None:
    _put(box / "new" / "both.host", _raw("In new"))
    _put(box / "cur" / f"both.host{SEP}2,", _raw("In cur"))
    _put(box / "cur" / f"twice.host{SEP}2,", _raw("Unflagged"))
    _put(box / "cur" / f"twice.host{SEP}2,S", _raw("Flagged"))
    _put(box / "new" / f"twice.host{SEP}2,T", _raw("Old"))
    # The same unique name in another folder is another message.
    _put(_make(box / ".Copy") / "cur" / f"both.host{SEP}2,S", _raw("Other folder"))
    results = convert_maildir(box)
    assert [result.subject for result in results] == ["In cur", "Flagged", "Other folder"]


@pytest.mark.parametrize("reverse", [False, True])
def test_order_and_duplicates_do_not_depend_on_the_listing(
    box: Path, monkeypatch: pytest.MonkeyPatch, reverse: bool,
) -> None:
    _make(box / "B")
    _make(box / ".A")
    for path in (
        box / "new" / "1", box / "cur" / f"2{SEP}2,S", box / "cur" / f"2{SEP}2,", box / "new" / "3",
        box / "cur" / f"0{SEP}2,S", box / "B" / "new" / "0", box / ".A" / "cur" / "9",
    ):
        _put(path)
    original = maildir._entry_names
    monkeypatch.setattr(maildir, "_entry_names", lambda *args: sorted(original(*args), reverse=reverse))
    results = convert_maildir(box, options=ConvertOptions(dry_run=True))
    assert [result.source.relative_to(box).as_posix() for result in results] == [
        f"cur/0{SEP}2,S", "new/1", f"cur/2{SEP}2,S", "new/3", ".A/cur/9", "B/new/0",
    ]


def test_message_moved_to_cur_during_the_listing_is_not_lost(box: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _put(box / "new" / "1.host")
    original = maildir._entry_names
    target = box / "cur" / f"1.host{SEP}2,S"

    def move_after_first_listing(directory: Path, dir_fd: int | None = None) -> list[str]:
        names = original(directory, dir_fd)
        if directory.name in {"cur", "new"} and not target.exists():
            (box / "new" / "1.host").rename(target)
        return names

    monkeypatch.setattr(maildir, "_entry_names", move_after_first_listing)
    result, = convert_maildir(box)
    assert result.success and result.source == target


def test_hard_linked_copies_are_separate_messages(box: Path) -> None:
    first = _put(box / "cur" / "1")
    os.link(first, _make(box / ".Copy") / "cur" / "1")
    assert [result.success for result in convert_maildir(box)] == [True, True]


# --- front matter ----------------------------------------------------------


@pytest.mark.parametrize("strip", [True, False])
def test_hidden_text_in_names(box: Path, monkeypatch: pytest.MonkeyPatch, strip: bool) -> None:
    unique_name, folder = f"1{TAG}.ho{RLO}st", f"Wo{TAG}rk"
    _put(_make(box / f".{folder}") / "cur" / f"{unique_name}{SEP}2,S")
    diagnostics: list[Any] = []
    original = maildir._build_rendered_markdown

    def record(*args: Any, **kwargs: Any) -> Any:
        rendered = original(*args, **kwargs)
        diagnostics.append(rendered[3])
        return rendered

    monkeypatch.setattr(maildir, "_build_rendered_markdown", record)
    result, = convert_maildir(box, options=ConvertOptions(strip_hidden_text=strip))
    front = _front_matter(result)
    if strip:
        assert (front["source"], front["source_maildir"]["folder"]) == ("1.host", "Work")
        assert diagnostics[0]["stripped_hidden_text"]["count"] == 3
    else:
        assert (front["source"], front["source_maildir"]["folder"]) == (unique_name, folder)
        assert "stripped_hidden_text" not in diagnostics[0]
    # An output name never holds them.
    assert result.output is not None and result.output.parent.name == "Wo__rk"


def test_name_with_nothing_left_after_cleaning(box: Path) -> None:
    _put(box / "cur" / f"{TAG}{SEP}2,S")
    result, = convert_maildir(box)
    front = _front_matter(result)
    assert front["source"] == "message"
    assert front["source_maildir"] == {"folder": "", "subdir": "cur", "flags": ["seen"], "keywords": []}


@posix_names
def test_names_cannot_inject_front_matter(box: Path) -> None:
    _put(_make(box / ".x\nsubject: forged") / "cur" / "1\nsender: forged")
    front = _front_matter(convert_maildir(box, options=ConvertOptions(strip_hidden_text=False))[0])
    assert (front["subject"], front["sender"]) == ("Hello there", "a@example.com")
    assert front["source"] == "1\nsender: forged"


def test_emlx_suffix_is_still_rfc_5322(box: Path) -> None:
    _put(box / "cur" / "1.emlx")
    _put(box / "cur" / "2.partial.emlx")
    results = convert_maildir(box)
    assert [result.success for result in results] == [True, True]
    front = _front_matter(results[0])
    assert front["source"] == "1.emlx" and "source_emlx" not in front


# --- output ----------------------------------------------------------------


@posix_names
def test_notes_are_never_named_after_the_source(box: Path) -> None:
    subjects = ["", "", "\u4f1a\u8b70", "nul", "x" * 300, "../../etc/passwd"]
    for index, subject in enumerate(subjects):
        _put(box / "cur" / f"{index}.host:2,S", _raw(subject))
    convert_maildir(box)
    assert _files(box.parent / "Mail.markdown") == sorted([
        "message.md", "message-2.md", "message-3.md", "_nul.md", f"{'x' * 100}.md", "etc-passwd.md",
    ])


@both_modes
def test_existing_notes_are_kept(box: Path, tmp_path: Path) -> None:
    _put(box / "cur" / "1")
    out = tmp_path / "out.md"
    for _ in range(2):
        assert convert_maildir(box, output=out)[0].success
    assert _files(out) == ["hello-there-2.md", "hello-there.md"]


@both_modes
def test_dry_run_creates_nothing(box: Path, tmp_path: Path) -> None:
    _put(_make(box / ".Sent") / "cur" / "1")
    before = _tree(tmp_path)
    for output in (None, tmp_path / "out"):
        result, = convert_maildir(box, output=output, options=ConvertOptions(dry_run=True))
        assert (result.success, result.output, result.dry_run) == (True, None, True)
    assert _tree(tmp_path) == before


@both_modes
def test_failed_write_leaves_no_partial_note(box: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _put(box / "cur" / "1", _raw("First"))
    _put(box / "cur" / "2", _raw("Second"))
    original = maildir._open_collision_safe_output

    class Full:
        def __init__(self, handle: Any) -> None:
            self._handle = handle

        def __enter__(self) -> Full:
            return self

        def __exit__(self, *_exc: object) -> None:
            self._handle.close()

        def fileno(self) -> int:
            return self._handle.fileno()

        def write(self, text: str) -> None:
            self._handle.write(text[:5])
            raise OSError(28, "No space left on device")

    def open_output(target: Path, **kwargs: Any) -> Any:
        handle, created = original(target, **kwargs)
        return (Full(handle) if target.stem == "first" else handle), created

    monkeypatch.setattr(maildir, "_open_collision_safe_output", open_output)
    first, second = convert_maildir(box, output=tmp_path / "out")
    assert not first.success and "No space left" in (first.error or "") and second.success
    assert _files(tmp_path / "out") == ["second.md"]


@both_modes
@posix_renames
@pytest.mark.parametrize("swapped", ["output", "folder", "file"])
def test_failed_write_removes_no_other_file(
    box: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, swapped: str,
) -> None:
    _put(_make(box / ".Sent") / "cur" / "1", _raw("First"))
    out, other = tmp_path / "out", tmp_path / "other"
    (other / "Sent").mkdir(parents=True)
    kept = {"output": other / "Sent" / "first.md", "folder": other / "first.md", "file": tmp_path / "kept.md"}[swapped]
    _put(kept, b"kept")
    original = maildir._open_collision_safe_output

    class Swapped:
        def __init__(self, handle: Any) -> None:
            self._handle = handle

        def __enter__(self) -> Swapped:
            return self

        def __exit__(self, *_exc: object) -> None:
            self._handle.close()

        def fileno(self) -> int:
            return self._handle.fileno()

        def write(self, _text: str) -> None:
            if swapped == "file":
                os.replace(kept, out / "Sent" / "first.md")
            else:
                victim = out if swapped == "output" else out / "Sent"
                victim.rename(tmp_path / "moved")
                other.rename(victim)
            raise OSError(errno.ENOSPC, "No space left on device")

    def open_output(target: Path, **kwargs: Any) -> Any:
        handle, created = original(target, **kwargs)
        return Swapped(handle), created

    monkeypatch.setattr(maildir, "_open_collision_safe_output", open_output)
    result, = convert_maildir(box, output=out)
    assert not result.success and "No space left" in (result.error or "")
    assert (out / "Sent" / "first.md").read_bytes() == b"kept"


def test_unencodable_note_creates_no_file(box: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _put(box / "cur" / "1")
    monkeypatch.setattr(maildir, "serialize_markdown", lambda _rendered: "a\ud800b")
    for dry_run in (True, False):
        result, = convert_maildir(box, output=tmp_path / "out", options=ConvertOptions(dry_run=dry_run))
        assert not result.success and not (tmp_path / "out").exists()


def test_unexpected_parser_error_is_one_failure(box: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _put(box / "cur" / "1", _raw("Bad"))
    _put(box / "cur" / "2", _raw("Good"))
    original = maildir.parse_eml_bytes

    def parse(raw: bytes, **kwargs: Any) -> Any:
        if b"Bad" in raw:
            raise KeyError("private content")
        return original(raw, **kwargs)

    monkeypatch.setattr(maildir, "parse_eml_bytes", parse)
    bad, good = convert_maildir(box)
    assert (bad.success, bad.error) == (False, "Message conversion failed (KeyError)") and good.success


# --- compressed messages ---------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        gzip.compress(_raw()),
        bz2.compress(_raw()),
        bz2.compress(b""),
        # Its checksum starts with "5:\n", so the stream starts like a header line.
        bz2.compress(b"From: a@example.org\r\nSubject: 13295\r\n\r\nHi\r\n"),
        b"\x28\xb5\x2f\xfd" + _raw(),
        lzma.compress(_raw()),
        b"\x04\x22\x4d\x18" + _raw(),
        b"\x02\x21\x4c\x18" + _raw(),
        b"\x50\x2a\x4d\x18\x00\x00\x00\x00\x28\xb5\x2f\xfd" + _raw(),
        b"\x5f\x2a\x4d\x18\x01\x00\x00\x00x\x04\x22\x4d\x18" + _raw(),
    ],
    ids=["gzip", "bzip2", "bzip2-empty", "bzip2-header-line", "zstd", "xz", "lz4", "lz4-legacy", "skippable-zstd", "skippable-lz4"],
)
@pytest.mark.parametrize("dry_run", [True, False])
def test_compressed_message_is_refused(box: Path, raw: bytes, dry_run: bool) -> None:
    source = _put(box / "cur" / f"1.host,S=10{SEP}2,S", raw)
    _put(box / "cur" / "2.host")
    compressed, plain = convert_maildir(box, options=ConvertOptions(dry_run=dry_run))
    assert (compressed.success, compressed.error_code, compressed.error) == (
        False, COMPRESSED_MESSAGE_CODE, COMPRESSED_MESSAGE_ERROR,
    )
    assert (compressed.source, compressed.output) == (source, None) and plain.success
    assert COMPRESSED_MESSAGE_CODE == "maildir_compressed_message"
    assert dry_run or _files(box.parent / "Mail.markdown") == ["hello-there.md"]


@pytest.mark.parametrize(
    "raw",
    [
        b"BZh9-Header: 1\n" + _raw(),
        b"BZh91AY&SY: hi\nSubject: header\n\nplain",
        b"BZh91AY&SY : hi\r\nSubject: header\r\n\r\nplain",
        b"BZh91AY&SY: hi\n",
        b"BZh91AY&SY: hi\nSubject: header\n\n" + b"plain text\n" * 10_000,
        b"P*M: 1\n" + _raw(),
    ],
)
def test_header_that_resembles_a_signature_converts(box: Path, raw: bytes) -> None:
    _put(box / "cur" / "1", raw)
    assert convert_maildir(box)[0].success


def test_bzip2_block_larger_than_the_sample() -> None:
    # A whole block must be read before anything comes out.
    packed = bytearray(bz2.compress(os.urandom(200_000)))
    packed[10:14] = b"5:\n\xb0"
    assert maildir._HEADER_LINE_RE.match(packed) and maildir._is_compressed(bytes(packed))


# --- hostile trees and lazy iteration --------------------------------------


@both_modes
def test_symlinks_are_not_followed(box: Path, tmp_path: Path) -> None:
    outside = _make(tmp_path / "outside")
    secret = _put(outside / "cur" / "secret", _raw("Secret"))
    _symlink(box / ".Linked", outside)
    _symlink(box / "cur" / "link", secret)
    _symlink(box / "new" / "dangling", tmp_path / "missing")
    half = box / ".Half"
    (half / "new").mkdir(parents=True)
    _symlink(half / "cur", outside / "cur")
    _symlink(box / "self", box)
    own = _put(box / "cur" / "own")
    assert [result.source for result in convert_maildir(box)] == [own]


def test_junctions_are_not_followed(box: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _put(_make(box / "Junction") / "cur" / "1")
    own = _put(box / "cur" / "own")
    monkeypatch.setattr(Path, "is_junction", lambda self: self.name == "Junction")
    assert [result.source for result in convert_maildir(box)] == [own]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs POSIX FIFOs")
def test_fifos_are_skipped_or_refused_without_blocking(box: Path) -> None:
    os.mkfifo(box / "cur" / "fifo")
    os.mkfifo(box / "new" / "fifo2")
    swapped = _put(box / "cur" / "message")
    results = _start(box)
    swapped.unlink()
    os.mkfifo(swapped)
    result, = results
    assert not result.success and "Cannot verify" in (result.error or "")


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs permissions that apply")
def test_unreadable_entries(box: Path) -> None:
    locked = _make(box / ".Locked")
    _put(locked / "cur" / "1")
    message = _put(box / "cur" / "1")
    try:
        locked.chmod(0)
        message.chmod(0)
        result, = convert_maildir(box)
    finally:
        locked.chmod(0o700)
        message.chmod(0o600)
    assert (result.success, result.source) == (False, message)


@both_modes
def test_replaced_messages_are_not_read(box: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    names = ["a-replaced", "b-removed", "c-linked", "d-kept"]
    sources = [_put(box / "cur" / name) for name in names]
    secret = _put(tmp_path / "secret", _raw("Secret"))
    parsed: list[bytes] = []
    original = maildir.parse_eml_bytes
    monkeypatch.setattr(
        maildir, "parse_eml_bytes", lambda raw, **kwargs: parsed.append(raw) or original(raw, **kwargs),
    )
    results = _start(box)
    replacement = _put(tmp_path / "replacement", _raw("Replacement"))
    os.replace(replacement, sources[0])
    sources[1].unlink()
    sources[2].unlink()
    _symlink(sources[2], secret)

    collected = list(results)
    assert [result.source for result in collected] == sources
    assert [result.success for result in collected] == [False, False, False, True]
    assert all("Cannot verify the admitted source file" in (result.error or "") for result in collected[:3])
    assert parsed == [_raw()]
    assert _files(tmp_path / "Mail.markdown") == ["hello-there.md"]


@both_modes
def test_directory_swapped_for_a_link_is_not_read(box: Path, tmp_path: Path) -> None:
    folder = _make(box / ".Sent")
    source = _put(folder / "cur" / "1")
    results = _start(box)
    # The same inode, so only the resolved path shows the escape.
    (folder / "cur").rename(tmp_path / "moved")
    _symlink(folder / "cur", tmp_path / "moved")
    result, = results
    assert (result.success, result.source) == (False, source)


@both_modes
@pytest.mark.parametrize(
    ("listed", "opened", "converts"),
    [
        ((12, 0), (12, 0), True),
        ((12, 0), (21, 0), False),
        ((12, 0), (12, 99), False),
        ((12, 0), (21, 99), False),
        ((12, 5), (12, 0), False),
        ((0, 0), (12, 0), False),
        ((0, 123), (12, 123), False),
    ],
)
def test_identity_without_inode_numbers(
    box: Path, monkeypatch: pytest.MonkeyPatch,
    listed: tuple[int, int], opened: tuple[int, int], converts: bool,
) -> None:
    _put(box / "cur" / "1")
    original = maildir._identity
    current = [listed]
    monkeypatch.setattr(
        maildir, "_identity", lambda info: current[0] if stat.S_ISREG(info.st_mode) else original(info),
    )
    results = _start(box)
    current[0] = opened
    result = next(results)
    assert result.success is converts
    assert converts or "Cannot verify the admitted source file" in (result.error or "")


@both_modes
@pytest.mark.parametrize("folder", ["", ".Sent"])
def test_cur_replaced_before_it_is_listed(
    box: Path, monkeypatch: pytest.MonkeyPatch, folder: str,
) -> None:
    directory = _make(box / folder) if folder else box
    _put(directory / "tmp" / "delivering", _raw("Unfinished"))
    original = maildir._find_folders

    def find_then_swap(source_dir: Path) -> Any:
        folders = original(source_dir)
        (directory / "cur").rename(directory / "old")
        _symlink(directory / "cur", directory / "tmp")
        return folders

    monkeypatch.setattr(maildir, "_find_folders", find_then_swap)
    assert convert_maildir(box) == []


@both_modes
@pytest.mark.parametrize("swapped", ["cur", "parent"])
def test_directory_replaced_before_the_message_is_read(
    box: Path, monkeypatch: pytest.MonkeyPatch, swapped: str,
) -> None:
    folder = _make(box / "Archive" / "2025")
    message = _put(folder / "cur" / "delivering")
    _make(box / "Other" / "2025")
    # The same file, so only the directory shows the replacement.
    os.link(message, folder / "tmp" / "delivering")
    os.link(message, box / "Other" / "2025" / "cur" / "delivering")
    monkeypatch.setattr(maildir, "parse_eml_bytes", lambda *_args, **_kwargs: pytest.fail("read a replaced message"))
    results = _start(box, options=ConvertOptions(dry_run=True))
    if swapped == "cur":
        (folder / "cur").rename(folder / "old")
        _symlink(folder / "cur", folder / "tmp")
    else:
        (box / "Archive").rename(box / "Old")
        _symlink(box / "Archive", box / "Other")
    first = next(results)
    assert (first.source, first.success) == (message, False)
    assert "Cannot verify the admitted source file" in (first.error or "")


@both_modes
def test_real_directory_in_place_of_cur_is_not_read(box: Path) -> None:
    source = _put(box / "cur" / "1")
    results = _start(box)
    (box / "cur").rename(box / "old")
    (box / "cur").mkdir()
    os.link(box / "old" / "1", source)
    result, = results
    assert (result.success, result.source) == (False, source)


@pytest.mark.parametrize("how", ["break", "close"])
def test_stopping_early_leaves_the_rest(box: Path, monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    for name in "abc":
        _put(box / "cur" / name, _raw(name))
    opened: list[str] = []
    original = maildir._open_message

    def record(listed: Path, dir_fd: int | None) -> Any:
        opened.append(listed.name)
        return original(listed, dir_fd)

    monkeypatch.setattr(maildir, "_open_message", record)
    options = ConvertOptions()
    results = _start(box, options=options)
    assert opened == [] and not (box.parent / "Mail.markdown").exists()
    options.dry_run = True  # The run keeps its own copy.
    _put(box / "cur" / "0-later")
    if how == "break":
        for _result in results:
            break
    else:
        next(results)
        results.close()
    assert opened == ["a"] and _files(box.parent / "Mail.markdown") == ["a.md"]


@both_modes
def test_removed_maildir_gives_one_failure_per_message(box: Path) -> None:
    _put(box / "cur" / "1")
    _put(box / "new" / "2")
    results = _start(box)
    shutil.rmtree(box)
    assert [result.success for result in results] == [False, False]


# --- exports and surfaces that stay as they were ---------------------------


def test_exports_are_lazy() -> None:
    code = (
        "import sys, dead_letter.core as core\n"
        "assert 'dead_letter.core.maildir' not in sys.modules\n"
        "assert {'convert_maildir', 'iter_convert_maildir'} <= set(core.__all__)\n"
        "from dead_letter.core import convert_maildir, iter_convert_maildir\n"
        "module = sys.modules['dead_letter.core.maildir']\n"
        "assert convert_maildir is module.convert_maildir and iter_convert_maildir is module.iter_convert_maildir\n"
        "assert 'mailbox' not in sys.modules\n"
    )
    completed = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=False)
    assert completed.returncode == 0, completed.stderr


def test_other_directory_conversions_do_not_detect_a_maildir(box: Path, tmp_path: Path) -> None:
    _put(box / "cur" / f"1.host{SEP}2,S")
    _put(box / "new" / "2.host")
    assert convert_dir(box) == [] and list(iter_convert_dir(box)) == []
    _put(box / "cur" / "3.eml")
    mcp_server = pytest.importorskip("dead_letter.backend.mcp_server")
    summary = json.loads(mcp_server.convert_directory(str(box), output_directory=str(tmp_path / "out")))
    assert (summary["total"], summary["successes"]) == (1, 1)
    assert _files(tmp_path / "out") == ["cur/hello-there.md"]
