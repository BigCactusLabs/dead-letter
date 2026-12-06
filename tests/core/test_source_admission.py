"""Source reads bound to one descriptor, and the directory admission walk."""

from __future__ import annotations

import errno
import os
import stat
import threading
from pathlib import Path

import pytest

from dead_letter.core import ConvertOptions, _pipeline, convert, convert_dir, convert_to_bundle
from dead_letter.core.mime import (
    APPLEDOUBLE_MAGIC,
    CandidateChangedError,
    NotRegularFileError,
    is_appledouble_sidecar,
    parse_eml,
)

needs_fifo = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO requires POSIX")


def _eml(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "From: Sender <sender@example.com>\n"
        "To: Reader <reader@example.com>\n"
        "Subject: Synthetic\n"
        "Date: Thu, 05 Mar 2026 10:20:00 +0000\n"
        "MIME-Version: 1.0\n"
        "Content-Type: text/plain; charset=utf-8\n"
        "\n"
        f"{body}\n",
        encoding="utf-8",
    )
    return path


def _replace_atomically(path: Path, body: str) -> None:
    """Swap in a new inode under the same name, as an editor's atomic save does."""
    staged = _eml(path.with_name(f".{path.name}.staged"), body)
    os.replace(staged, path)


def _run_bounded(call, fifo: Path, timeout: float = 10.0):
    """Run ``call`` in a thread; fail loudly if it is still blocked on ``fifo``."""
    outcome: dict[str, object] = {}

    def target() -> None:
        try:
            outcome["value"] = call()
        except BaseException as exc:  # re-raised in the test thread
            outcome["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        # Give a blocked reader end-of-file so the daemon thread can finish.
        for _ in range(100):
            try:
                os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
            except OSError:
                pass
            thread.join(0.05)
            if not thread.is_alive():
                break
        pytest.fail(f"blocked on the FIFO {fifo.name} for {timeout} s")
    if "error" in outcome:
        raise outcome["error"]  # type: ignore[misc]
    return outcome["value"]


def _texts(root: Path) -> str:
    return "\n".join(
        path.read_text(encoding="utf-8", errors="replace") for path in root.rglob("*") if path.is_file()
    )


# Single-file reads -----------------------------------------------------------


@needs_fifo
def test_parse_eml_rejects_a_fifo_without_blocking(tmp_path: Path) -> None:
    fifo = tmp_path / "pipe.eml"
    os.mkfifo(fifo)

    def parse() -> object:
        with pytest.raises(OSError, match="regular file"):
            parse_eml(fifo)
        return True

    assert _run_bounded(parse, fifo) is True


@needs_fifo
def test_convert_fails_promptly_on_a_fifo_named_eml(tmp_path: Path) -> None:
    fifo = tmp_path / "pipe.eml"
    os.mkfifo(fifo)

    result = _run_bounded(lambda: convert(fifo, output=tmp_path / "out"), fifo)

    assert result.success is False
    assert result.output is None
    assert "regular file" in (result.error or "")
    assert not (tmp_path / "out").exists()


@needs_fifo
@pytest.mark.parametrize("handling", ["copy", "move", "delete"])
def test_bundle_fails_promptly_on_a_fifo_named_eml(tmp_path: Path, handling: str) -> None:
    fifo = tmp_path / "pipe.eml"
    os.mkfifo(fifo)
    root = tmp_path / "bundles"

    result = _run_bounded(
        lambda: convert_to_bundle(fifo, bundle_root=root, source_handling=handling), fifo
    )

    assert result.success is False
    assert result.bundle is None
    assert stat.S_ISFIFO(os.lstat(fifo).st_mode)
    assert not root.exists() or list(root.iterdir()) == []


def test_delete_eml_leaves_a_source_replaced_after_the_read(tmp_path: Path, monkeypatch) -> None:
    source = _eml(tmp_path / "in" / "a.eml", "original body")
    out = tmp_path / "out"
    real_open = _pipeline._open_collision_safe_output

    def replace_then_open(target: Path):
        _replace_atomically(source, "replacement body")
        return real_open(target)

    monkeypatch.setattr(_pipeline, "_open_collision_safe_output", replace_then_open)

    result = convert(source, output=out, options=ConvertOptions(delete_eml=True))

    assert result.success is False
    assert result.output is None
    assert "replacement body" in source.read_text(encoding="utf-8")
    assert list(out.glob("*.md")) == []


def test_destructive_source_check_requires_a_file_index(tmp_path: Path) -> None:
    source = _eml(tmp_path / "mail.eml", "original")
    fields = list(source.stat())
    fields[1] = 0
    with pytest.raises(OSError, match="Cannot verify source identity"):
        _pipeline._require_unchanged_source(source, os.stat_result(fields))
    assert source.is_file()


def test_delete_eml_through_a_symlinked_source_behaves_as_before(tmp_path: Path) -> None:
    real = _eml(tmp_path / "in" / "real.eml", "body")
    link = tmp_path / "in" / "link.eml"
    link.symlink_to(real)

    result = convert(link, output=tmp_path / "out", options=ConvertOptions(delete_eml=True))

    # The name is resolved before the read, so the link's target is what is deleted.
    assert result.success is True
    assert result.source == real.resolve()
    assert result.output is not None and result.output.is_file()
    assert not real.exists()
    assert link.is_symlink()


@pytest.mark.parametrize("handling", ["move", "delete"])
def test_bundle_through_a_symlinked_source_behaves_as_before(tmp_path: Path, handling: str) -> None:
    real = _eml(tmp_path / "in" / "real.eml", "body")
    link = tmp_path / "in" / "link.eml"
    link.symlink_to(real)

    result = convert_to_bundle(link, bundle_root=tmp_path / "bundles", source_handling=handling)

    assert result.success is True
    assert result.source == real.resolve()
    assert not real.exists()
    assert link.is_symlink()
    if handling == "move":
        assert result.source_artifact == result.bundle / "real.eml"
        assert "body" in result.source_artifact.read_text(encoding="utf-8")
    else:
        assert result.source_artifact is None


@pytest.mark.parametrize("handling", ["move", "delete"])
def test_bundle_leaves_a_source_replaced_after_the_read(
    tmp_path: Path, monkeypatch, handling: str
) -> None:
    source = _eml(tmp_path / "in" / "a.eml", "original body")
    root = tmp_path / "bundles"
    real_write = _pipeline._write_attachment_parts

    def replace_then_write(parts, target_dir):
        _replace_atomically(source, "replacement body")
        return real_write(parts, target_dir)

    monkeypatch.setattr(_pipeline, "_write_attachment_parts", replace_then_write)

    result = convert_to_bundle(source, bundle_root=root, source_handling=handling)

    assert result.success is False
    assert result.bundle is None
    assert "replacement body" in source.read_text(encoding="utf-8")
    assert list(root.iterdir()) == []


def test_bundle_copy_keeps_the_bytes_that_were_parsed(tmp_path: Path, monkeypatch) -> None:
    source = _eml(tmp_path / "in" / "a.eml", "original body")
    original = source.read_bytes()
    os.chmod(source, 0o640)
    os.utime(source, ns=(1_600_000_000_123_456_789, 1_500_000_000_987_654_321))
    before = source.stat()
    real_write = _pipeline._write_attachment_parts

    def replace_then_write(parts, target_dir):
        _replace_atomically(source, "replacement body")
        return real_write(parts, target_dir)

    monkeypatch.setattr(_pipeline, "_write_attachment_parts", replace_then_write)

    result = convert_to_bundle(source, bundle_root=tmp_path / "bundles", source_handling="copy")

    assert result.success is True
    assert result.source_artifact is not None
    assert result.source_artifact.read_bytes() == original
    assert "original body" in result.markdown.read_text(encoding="utf-8")
    copied = os.stat(result.source_artifact)
    assert copied.st_mtime_ns == before.st_mtime_ns
    assert stat.S_IMODE(copied.st_mode) == stat.S_IMODE(before.st_mode)
    assert "replacement body" in source.read_text(encoding="utf-8")


def test_bundle_copy_preserves_copy2_metadata(tmp_path: Path) -> None:
    source = _eml(tmp_path / "in" / "a.eml", "body")
    os.chmod(source, 0o604)
    os.utime(source, ns=(1_600_000_000_000_000_000, 1_500_000_000_000_000_001))
    before = os.stat(source)

    result = convert_to_bundle(source, bundle_root=tmp_path / "bundles", source_handling="copy")

    assert result.success is True
    copied = os.stat(result.source_artifact)
    assert copied.st_mtime_ns == before.st_mtime_ns
    assert stat.S_IMODE(copied.st_mode) == stat.S_IMODE(before.st_mode)
    assert getattr(copied, "st_flags", 0) == getattr(before, "st_flags", 0)
    assert result.source_artifact.read_bytes() == source.read_bytes()


@pytest.mark.skipif(not hasattr(os, "setxattr"), reason="requires Linux extended attributes")
def test_bundle_copy_keeps_extended_attributes_of_the_read_file(tmp_path: Path, monkeypatch) -> None:
    source = _eml(tmp_path / "a.eml", "original")
    try:
        os.setxattr(source, "user.provenance", b"original")
    except OSError as exc:
        if exc.errno in {errno.ENOTSUP, errno.EOPNOTSUPP}:
            pytest.skip("test volume has no extended attributes")
        raise
    real_write = _pipeline._write_attachment_parts

    def replace_then_write(parts, target_dir):
        _replace_atomically(source, "replacement")
        os.setxattr(source, "user.provenance", b"replacement")
        return real_write(parts, target_dir)

    monkeypatch.setattr(_pipeline, "_write_attachment_parts", replace_then_write)
    result = convert_to_bundle(source, bundle_root=tmp_path / "bundles", source_handling="copy")

    assert result.success
    assert os.getxattr(result.source_artifact, "user.provenance") == b"original"


@pytest.mark.parametrize(("failing", "code"), [
    ("setxattr", errno.EACCES),
    ("setxattr", errno.EPERM),
    ("setxattr", errno.E2BIG),
    ("setxattr", errno.ERANGE),
    ("getxattr", errno.EACCES),
])
def test_bundle_copy_skips_attributes_copy2_skips(
    tmp_path: Path, monkeypatch, failing: str, code: int
) -> None:
    source = _eml(tmp_path / "in" / "a.eml", "original")
    parsed = source.read_bytes()
    _xattr_stand_ins(monkeypatch, failing, code)

    result = convert_to_bundle(source, bundle_root=tmp_path / "bundles", source_handling="copy")

    assert result.success is True, result.error
    assert result.source_artifact.read_bytes() == parsed


@pytest.mark.parametrize(("failing", "code"), [
    ("setxattr", errno.EIO),
    ("setxattr", errno.ENOSPC),
    ("getxattr", errno.EIO),
    ("getxattr", errno.E2BIG),
    ("getxattr", errno.ERANGE),
])
def test_bundle_copy_fails_on_other_attribute_errors(
    tmp_path: Path, monkeypatch, failing: str, code: int
) -> None:
    source = _eml(tmp_path / "in" / "a.eml", "original")
    _xattr_stand_ins(monkeypatch, failing, code)

    result = convert_to_bundle(source, bundle_root=tmp_path / "bundles", source_handling="copy")

    assert result.success is False
    assert os.strerror(code) in (result.error or "")


def _xattr_stand_ins(monkeypatch, failing: str, code: int) -> None:
    """Linux-like os.*xattr where one call fails with code, on every platform."""

    def listxattr(*_args, **_kwargs):
        return ["system.nfs4_acl"]

    def getxattr(*_args, **_kwargs):
        if failing == "getxattr":
            raise OSError(code, os.strerror(code))
        return b"acl-bytes"

    def setxattr(*_args, **_kwargs):
        if failing == "setxattr":
            raise OSError(code, os.strerror(code))

    for name, stand_in in (("listxattr", listxattr), ("getxattr", getxattr), ("setxattr", setxattr)):
        monkeypatch.setattr(os, name, stand_in, raising=False)


# Directory admission ---------------------------------------------------------


def _walk_in(order: str, monkeypatch) -> None:
    """Pin the walk order the admission sees: natural, or the natural order reversed."""
    if order == "natural":
        return
    real = _pipeline._iter_tree_entries

    def reversed_walk(root: Path):
        yield from reversed(list(real(root)))

    monkeypatch.setattr(_pipeline, "_iter_tree_entries", reversed_walk)


@pytest.mark.parametrize("order", ["natural", "reversed"])
def test_alias_retention_prefers_the_real_file(tmp_path: Path, monkeypatch, order: str) -> None:
    root = (tmp_path / "root").resolve()
    real = _eml(root / "second" / "message.eml", "body")
    alias = root / "first" / "deep" / "alias.eml"
    alias.parent.mkdir(parents=True)
    alias.symlink_to(real)
    _walk_in(order, monkeypatch)

    assert _pipeline._iter_source_eml_files(root) == [real]


@pytest.mark.parametrize("order", ["natural", "reversed"])
def test_alias_retention_prefers_a_deeper_real_file(tmp_path: Path, monkeypatch, order: str) -> None:
    root = (tmp_path / "root").resolve()
    real = _eml(root / "z" / "deep" / "real.eml", "body")
    for name in ("a.eml", "b.eml"):
        (root / name).symlink_to(real)
    _walk_in(order, monkeypatch)

    assert _pipeline._iter_source_eml_files(root) == [real]


@pytest.mark.parametrize("order", ["natural", "reversed"])
def test_alias_only_pair_retains_the_first_path_in_sorted_order(
    tmp_path: Path, monkeypatch, order: str
) -> None:
    root = (tmp_path / "root").resolve()
    # The real file is outside the .eml filter, so only aliases are candidates.
    real = _eml(root / "store" / "message.txt", "body")
    shallow = root / "m.eml"
    deep = root / "a" / "x.eml"
    deep.parent.mkdir()
    shallow.symlink_to(real)
    deep.symlink_to(real)
    _walk_in(order, monkeypatch)

    # ("a", "x.eml") sorts before ("m.eml",): the order sorted() uses, not depth.
    assert _pipeline._iter_source_eml_files(root) == [deep]


def test_limited_walk_admits_what_the_unlimited_walk_admits(tmp_path: Path) -> None:
    root = (tmp_path / "root").resolve()
    real = _eml(root / "second" / "message.eml", "body")
    (root / "first").mkdir()
    (root / "first" / "alias.eml").symlink_to(real)
    for name in ("c.eml", "d/e.eml", "f.eml"):
        _eml(root / name, name)
    unlimited = _pipeline._iter_source_eml_files(root)

    assert sorted(_pipeline._admit_source_eml_files(root, limit=len(unlimited))) == unlimited
    # Over the limit, the walk may stop early; the caller only sees "more than".
    assert len(_pipeline._admit_source_eml_files(root, limit=len(unlimited) - 1)) == len(unlimited)


class _ListingThatFails:
    """An os.scandir stand-in that yields some entries, then raises OSError."""

    def __init__(self, entries: list[os.DirEntry], fail_after: int) -> None:
        self._entries = iter(entries[:fail_after])
        self.closed = False

    def __iter__(self):
        return self

    def __next__(self) -> os.DirEntry:
        try:
            return next(self._entries)
        except StopIteration:
            raise OSError(errno.EIO, "synthetic listing failure") from None

    def close(self) -> None:
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def test_listing_error_midway_keeps_earlier_entries_and_other_directories(
    tmp_path: Path, monkeypatch
) -> None:
    root = (tmp_path / "root").resolve()
    for name in ("top.eml", "broken/a_sub/inner.eml", "broken/b.eml", "broken/c.eml",
                 "broken/d.eml", "other/o.eml"):
        _eml(root / name, name)
    real_scandir = os.scandir
    listings: list[_ListingThatFails] = []

    def scandir(path):
        if Path(path) != root / "broken":
            return real_scandir(path)
        with real_scandir(path) as entries:
            ordered = sorted(entries, key=lambda entry: entry.name)
        listing = _ListingThatFails(ordered, fail_after=2)  # a_sub, then b.eml
        listings.append(listing)
        return listing

    monkeypatch.setattr(os, "scandir", scandir)

    admitted = _pipeline._iter_source_eml_files(root)

    assert [path.relative_to(root).as_posix() for path in admitted] == [
        "broken/a_sub/inner.eml",
        "broken/b.eml",
        "other/o.eml",
        "top.eml",
    ]
    assert len(listings) == 1 and listings[0].closed


def test_convert_dir_retains_the_real_file_for_an_alias(tmp_path: Path) -> None:
    root = (tmp_path / "root").resolve()
    real = _eml(root / "second" / "message.eml", "body")
    (root / "first" / "deep").mkdir(parents=True)
    (root / "first" / "deep" / "alias.eml").symlink_to(real)

    results = convert_dir(root, output=tmp_path / "out", options=ConvertOptions(dry_run=True))

    assert [result.source for result in results] == [real]
    assert results[0].success is True


def test_admission_records_the_followed_identity_of_each_file(tmp_path: Path) -> None:
    root = (tmp_path / "root").resolve()
    real = _eml(root / "second" / "message.eml", "body")
    plain = _eml(root / "plain.eml", "body")
    (root / "first").mkdir()
    (root / "first" / "alias.eml").symlink_to(real)

    files = _pipeline._admit_source_eml_files(root, limit=50)

    assert files == {
        path: (os.stat(path).st_dev, os.stat(path).st_ino) for path in (plain, real)
    }


def test_admitted_file_replaced_after_admission_is_not_read(tmp_path: Path) -> None:
    root = (tmp_path / "root").resolve()
    kept = _eml(root / "a.eml", "inside")
    replaced = _eml(root / "b.eml", "inside")
    files = _pipeline._admit_source_eml_files(root, limit=50)
    _replace_atomically(replaced, "REPLACED-AFTER-ADMISSION")
    out = tmp_path / "out"

    results = _pipeline._convert_admitted_eml_files(root, files, output=out, options=ConvertOptions())

    assert [result.success for result in results] == [True, False]
    assert [result.source for result in results] == [kept, replaced]
    assert "REPLACED-AFTER-ADMISSION" not in _texts(out)


def test_admission_without_a_file_index_fails_before_reading(tmp_path: Path, monkeypatch) -> None:
    root = (tmp_path / "root").resolve()
    unknown = _eml(root / "a.eml", "missing file index")
    known = _eml(root / "b.eml", "known file index")
    real_stat = os.stat

    def without_index(path, *args, **kwargs):
        info = real_stat(path, *args, **kwargs)
        if path == unknown:
            return os.stat_result((info.st_mode, 0, *tuple(info)[2:10]))
        return info

    with monkeypatch.context() as patched:
        patched.setattr(os, "stat", without_index)
        files = _pipeline._admit_source_eml_files(root, limit=50)

    real_open = _pipeline._open_regular_file

    def open_known(path):
        assert path != unknown, "a file with unknown identity was opened"
        return real_open(path)

    monkeypatch.setattr(_pipeline, "_open_regular_file", open_known)
    results = _pipeline._convert_admitted_eml_files(
        root, files, output=tmp_path / "out", options=ConvertOptions()
    )

    assert [(result.source, result.success) for result in results] == [(unknown, False), (known, True)]


# AppleDouble sidecar skipping ------------------------------------------------


def _write_appledouble(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(APPLEDOUBLE_MAGIC + b"\x00\x02\x00\x00" + b"Mac OS X        ")
    return path


def test_convert_dir_skips_appledouble_sidecars_but_keeps_real_dot_underscore_eml(
    tmp_path: Path,
) -> None:
    root = (tmp_path / "root").resolve()
    sidecar = _write_appledouble(root / "._mail.eml")
    nested_sidecar = _write_appledouble(root / "sub" / "._nested.eml")
    real_dot = _eml(root / "._real.eml", "actual mail starting with dot-underscore")
    normal = _eml(root / "mail.eml", "normal mail")

    assert _pipeline._iter_source_eml_files(root) == [real_dot, normal]

    out = tmp_path / "out"
    results = convert_dir(root, output=out)

    assert [result.source for result in results] == [real_dot, normal]
    assert all(result.success for result in results)
    assert sidecar.exists() and nested_sidecar.exists()
    assert len(list(out.rglob("*.md"))) == 2


def test_appledouble_symlink_alias_is_skipped_while_dot_underscore_alias_to_real_is_kept(
    tmp_path: Path,
) -> None:
    root = (tmp_path / "root").resolve()
    sidecar = _write_appledouble(root / "._hidden.eml")
    real = _eml(root / "real.eml", "actual mail")
    try:
        (root / "alias_to_sidecar.eml").symlink_to(sidecar)
        (root / "._alias_to_real.eml").symlink_to(real)
    except OSError as exc:
        if exc.errno in {errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EPERM} or getattr(exc, "winerror", None) == 1314:
            pytest.skip("symlinks unavailable on this platform")
        raise

    assert _pipeline._iter_source_eml_files(root) == [real]


@needs_fifo
def test_appledouble_check_does_not_block_on_fifo(tmp_path: Path) -> None:
    root = (tmp_path / "root").resolve()
    root.mkdir()
    fifo = root / "._fifo.eml"
    os.mkfifo(fifo)
    real = _eml(root / "real.eml", "hello")

    def scan_and_convert():
        admitted = _pipeline._iter_source_eml_files(root)
        results = convert_dir(root, output=tmp_path / "out")
        return admitted, results

    admitted, results = _run_bounded(scan_and_convert, fifo)
    assert admitted == [real]
    assert [result.source for result in results] == [real]
    assert results[0].success is True

    def direct_probe():
        with pytest.raises(OSError, match="regular file"):
            is_appledouble_sidecar(fifo)
        return True

    assert _run_bounded(direct_probe, fifo) is True


def test_is_appledouble_sidecar_propagates_missing_and_rejects_unresolved_or_swapped(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path.resolve()
    missing = root / "._missing.eml"
    with pytest.raises(FileNotFoundError):
        is_appledouble_sidecar(missing)

    real = _eml(root / "._real.eml", "body")
    assert is_appledouble_sidecar(real) is False

    sidecar = _write_appledouble(root / "._sidecar.eml")
    assert is_appledouble_sidecar(sidecar) is True

    # Single-file convert() is NOT skipped for ._ files.
    single_out = tmp_path / "single-out"
    single_result = convert(real, output=single_out)
    assert single_result.success is True

    try:
        link = root / "._link.eml"
        link.symlink_to(sidecar)
    except OSError as exc:
        if exc.errno in {errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EPERM} or getattr(exc, "winerror", None) == 1314:
            return
        raise
    with pytest.raises(OSError, match="Candidate changed"):
        is_appledouble_sidecar(link)

    real_fstat = os.fstat

    def zero_inode_fstat(fd: int):
        info = real_fstat(fd)
        return os.stat_result((info.st_mode, 0, *tuple(info)[2:10]))

    monkeypatch.setattr(os, "fstat", zero_inode_fstat)
    with pytest.raises(OSError, match="Candidate changed"):
        is_appledouble_sidecar(sidecar)


def test_convert_dir_does_not_drop_dot_underscore_eml_when_appledouble_probe_fails(
    tmp_path: Path, monkeypatch
) -> None:
    root = (tmp_path / "root").resolve()
    real_dot = _eml(root / "._real.eml", "actual mail starting with dot-underscore")
    normal = _eml(root / "normal.eml", "normal mail")

    real_open = os.open
    real_probe = _pipeline.is_appledouble_sidecar
    probe_attempts: list[Path] = []

    def spy_probe(path: Path) -> bool:
        probe_attempts.append(Path(path))
        return real_probe(path)

    def failing_open(path, *args, **kwargs):
        if Path(path) == real_dot:
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(_pipeline, "is_appledouble_sidecar", spy_probe)
    monkeypatch.setattr(os, "open", failing_open)

    assert _pipeline._iter_source_eml_files(root) == [real_dot, normal]
    assert probe_attempts == [real_dot]

    results = convert_dir(root, output=tmp_path / "out")

    assert [(result.source, result.success) for result in results] == [
        (real_dot, False),
        (normal, True),
    ]


def test_convert_dir_drops_swapped_or_nonregular_dot_underscore_candidate_without_reopening(
    tmp_path: Path, monkeypatch
) -> None:
    root = (tmp_path / "root").resolve()
    swapped = _eml(root / "._swapped.eml", "inside before swap")
    normal = _eml(root / "normal.eml", "normal mail")
    outside = _eml(tmp_path / "outside.eml", "OUTSIDE-SECRET-BODY")

    real_probe = _pipeline.is_appledouble_sidecar
    real_open = os.open
    opened_paths: list[Path] = []

    def spy_open(path, *args, **kwargs):
        opened_paths.append(Path(path))
        return real_open(path, *args, **kwargs)

    # Swap ._swapped.eml to an escaping symlink right before probing its header.
    def swap_to_escaping_symlink(path: Path) -> bool:
        if path == swapped:
            swapped.unlink()
            swapped.symlink_to(outside)
        return real_probe(path)

    with monkeypatch.context() as patched:
        patched.setattr(os, "open", spy_open)
        patched.setattr(_pipeline, "is_appledouble_sidecar", swap_to_escaping_symlink)
        out = tmp_path / "out"
        try:
            results = convert_dir(root, output=out)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                pytest.skip("symlinks unavailable on this platform")
            raise

    assert [result.source for result in results] == [normal]
    assert [result.success for result in results] == [True]
    assert swapped not in opened_paths
    assert outside not in opened_paths
    assert "OUTSIDE-SECRET-BODY" not in _texts(out)

    # Restore as regular file and simulate a non-regular swap during probe.
    swapped.unlink()
    _eml(swapped, "restored")

    def raise_nonregular(path: Path) -> bool:
        if path == swapped:
            raise NotRegularFileError(f"Expected a regular file: {path}")
        return real_probe(path)

    monkeypatch.setattr(_pipeline, "is_appledouble_sidecar", raise_nonregular)
    assert _pipeline._iter_source_eml_files(root) == [normal]


def test_is_appledouble_sidecar_raises_candidate_changed_without_opening_symlink_or_on_eloop(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path.resolve()
    sidecar = _write_appledouble(root / "._sidecar.eml")
    link = root / "._link.eml"
    try:
        link.symlink_to(sidecar)
    except OSError as exc:
        if exc.errno in {errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EPERM} or getattr(exc, "winerror", None) == 1314:
            pytest.skip("symlinks unavailable on this platform")
        raise

    opened: list[Path] = []
    real_open = os.open

    def spy_open(path, *args, **kwargs):
        opened.append(Path(path))
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(os, "open", spy_open)
        with pytest.raises(CandidateChangedError, match="Candidate changed"):
            is_appledouble_sidecar(link)
    assert opened == []

    # If O_NOFOLLOW catches a symlink swap between lstat() and os.open(), ELOOP maps to CandidateChangedError.
    def eloop_open(path, *args, **kwargs):
        if Path(path) == sidecar:
            raise OSError(errno.ELOOP, "Too many levels of symbolic links")
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(os, "open", eloop_open)
        with pytest.raises(CandidateChangedError, match="Candidate changed"):
            is_appledouble_sidecar(sidecar)

    # A symlink loop encountered during strict resolve also maps to CandidateChangedError.
    real_resolve = Path.resolve

    def looping_resolve(self: Path, *args, **kwargs):
        if self == sidecar and kwargs.get("strict"):
            raise RuntimeError("Symlink loop")
        return real_resolve(self, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(Path, "resolve", looping_resolve)
        with pytest.raises(CandidateChangedError, match="Candidate changed"):
            is_appledouble_sidecar(sidecar)
