"""Apple Mail ``.mbox`` directories: classification and export-package conversion."""

from __future__ import annotations

import io
import os
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import yaml
from mcp.server.mcpserver.exceptions import ToolError

from dead_letter.backend import mcp_server
from dead_letter.core import apple_mail, mbox_resume
from dead_letter.core import mbox_import as importer
from dead_letter.core.apple_mail import (
    AppleMailMboxClassification,
    AppleMailMboxError,
    classify_apple_mail_mbox,
    ensure_output_outside_package,
)
from dead_letter.core.mbox import MboxFormatError, MboxLimits, _frame_mbox
from dead_letter.core.mbox_import import MboxConversion, convert_mbox
from dead_letter.core.types import ConvertOptions

POSTMARK = b"From sender@example.test Thu Jun 11 00:38:38 2020\n"
METADATA = ("Info.plist", "table_of_contents", "mbox.plist")
APPLEDOUBLE = b"\x00\x05\x16\x07\x00\x02\x00\x00"
TIMEOUT = 30

needs_symlinks = pytest.mark.skipif(sys.platform == "win32", reason="needs unprivileged symlinks")
needs_fifo = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")

# The five conversion paths, as convert_mbox() options.
PATHS: dict[str, dict[str, Any]] = {
    "in-process": {},
    "timed": {"timeout_seconds": TIMEOUT},
    "parallel": {"timeout_seconds": TIMEOUT, "workers": 2},
    "resume": {"resume": True},
    "resume-parallel": {"resume": True, "timeout_seconds": TIMEOUT, "workers": 2},
}
RESUMED = ("resume", "resume-parallel")


def message(index: int, body: str = "Body") -> bytes:
    return f"From: sender@example.test\nSubject: Synthetic {index}\n\n{body} {index}\n\n".encode()


def stream(count: int = 3, body: str = "Body") -> bytes:
    return b"".join(POSTMARK + message(index, body) for index in range(1, count + 1))


def emlx() -> bytes:
    body = message(1)
    return b"%d\n" % len(body) + body + b'<?xml version="1.0"?>\n<plist version="1.0"><dict/></plist>\n'


def package(root: Path, name: str = "Foo.mbox", data: bytes | None = None) -> Path:
    """An export package whose metadata files hold bytes no parser would accept."""
    directory = root.resolve() / name
    directory.mkdir()
    (directory / "mbox").write_bytes(stream() if data is None else data)
    for metadata in METADATA:
        (directory / metadata).write_bytes(b"\xff\x00poison<!ENTITY")
    return directory


def put(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def run(source: Path, **options: Any) -> list[MboxConversion]:
    with closing(convert_mbox(source, **options)) as results:
        return list(results)


def front_matter(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8").split("---\n")[1])


def tree(root: Path) -> dict[str, bytes | None]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes() if path.is_file() else None
        for path in sorted(root.rglob("*"))
    }


# Classification -----------------------------------------------------------


def test_export_package_never_opens_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = package(tmp_path)
    for name in METADATA:
        (source / name).chmod(0)
    opened: list[str] = []
    real_os_open, real_io_open = os.open, io.open

    def os_open(path: Any, *args: Any, **kwargs: Any) -> int:
        opened.append(os.path.basename(os.fspath(path)))
        return real_os_open(path, *args, **kwargs)

    def io_open(path: Any, *args: Any, **kwargs: Any) -> Any:
        if not isinstance(path, int):
            opened.append(os.path.basename(os.fspath(path)))
        return real_io_open(path, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(os, "open", os_open)
        patched.setattr(io, "open", io_open)
        found = classify_apple_mail_mbox(source)
        assert opened == ["mbox"]
        results = run(source)
    info = (source / "mbox").stat()
    assert found == AppleMailMboxClassification(
        "export_package", source, source.parent / "Foo.markdown", source / "mbox",
        (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns),
    )
    assert [result.success for result in results] == [True] * 3
    assert not set(opened) & set(METADATA)


@pytest.mark.parametrize("name", ["Messages/12345.emlx", "Data/0/1/Messages/99.partial.emlx", "Messages/7.EMLX"])
def test_mail_store(tmp_path: Path, name: str) -> None:
    source = tmp_path.resolve() / "INBOX.mbox"
    put(source / name, emlx())
    found = classify_apple_mail_mbox(source)
    assert found.kind == "mail_store"
    assert (found.package_root, found.inner_mbox, found.inner_signature) == (source, None, None)
    assert found.default_output == source.parent / "INBOX.markdown"


def test_ambiguous(tmp_path: Path) -> None:
    source = package(tmp_path)
    put(source / "Messages" / "1.emlx", emlx())
    found = classify_apple_mail_mbox(source)
    assert (found.kind, found.inner_mbox) == ("ambiguous", None)


def test_plain_directory(tmp_path: Path) -> None:
    source = tmp_path / "foo.mbox"
    put(source / "a.eml", message(1))
    assert classify_apple_mail_mbox(source).kind == "plain_directory"


def test_appledouble_sidecars_are_not_messages(tmp_path: Path) -> None:
    source = package(tmp_path)
    put(source / "Messages" / "._1.emlx", APPLEDOUBLE)
    assert classify_apple_mail_mbox(source).kind == "export_package"
    # Only the magic bytes confirm a sidecar, as in directory conversion.
    put(source / "Messages" / "._2.emlx", emlx())
    assert classify_apple_mail_mbox(source).kind == "ambiguous"


@needs_symlinks
def test_escaping_and_looping_links_are_not_messages(tmp_path: Path) -> None:
    outside = put(tmp_path / "outside" / "1.emlx", emlx())
    source = package(tmp_path)
    plain = tmp_path / "plain.mbox"
    plain.mkdir()
    for directory in (source, plain):
        (directory / "escape.emlx").symlink_to(outside)
        (directory / "loop.emlx").symlink_to(directory / "loop.emlx")
        (directory / "linked").symlink_to(outside.parent, target_is_directory=True)
    assert classify_apple_mail_mbox(source).kind == "export_package"
    assert classify_apple_mail_mbox(plain).kind == "plain_directory"


@needs_symlinks
def test_symlinked_inner_mbox_is_refused(tmp_path: Path) -> None:
    source = package(tmp_path)
    (source / "mbox").rename(source / "other")
    outside = put(tmp_path / "elsewhere.mbox", stream())
    for target in (source / "other", outside, tmp_path / "missing", source / "mbox"):
        (source / "mbox").symlink_to(target)
        with pytest.raises(AppleMailMboxError, match="regular file") as caught:
            classify_apple_mail_mbox(source)
        assert caught.value.code == "apple_mail_unsafe_package"
        with pytest.raises(AppleMailMboxError, match="regular file"):
            run(source)
        (source / "mbox").unlink()
    assert not (tmp_path / "Foo.markdown").exists()


@needs_fifo
def test_fifo_inner_mbox_is_refused_without_blocking(tmp_path: Path) -> None:
    source = tmp_path / "Foo.mbox"
    source.mkdir()
    os.mkfifo(source / "mbox")
    with pytest.raises(AppleMailMboxError) as caught:
        classify_apple_mail_mbox(source)
    assert caught.value.code == "apple_mail_unsafe_package"


@needs_symlinks
def test_inner_mbox_swapped_while_opening_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = package(tmp_path)
    outside = put(tmp_path / "elsewhere", stream())
    real = os.open

    def swapped(path: Any, *args: Any, **kwargs: Any) -> int:
        (source / "mbox").unlink()
        (source / "mbox").symlink_to(outside)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", swapped)
    with pytest.raises(AppleMailMboxError) as caught:
        classify_apple_mail_mbox(source)
    assert caught.value.code == "apple_mail_unsafe_package"


def test_mbox_subdirectory_is_not_an_inner_file(tmp_path: Path) -> None:
    source = tmp_path / "foo.mbox"
    put(source / "mbox" / "a.eml", message(1))
    assert classify_apple_mail_mbox(source).kind == "plain_directory"
    put(source / "mbox" / "1.emlx", emlx())
    assert classify_apple_mail_mbox(source).kind == "mail_store"


@pytest.mark.parametrize("name", ["MBOX", "Mbox", "mbox.txt"])
def test_only_the_exact_inner_name_counts(tmp_path: Path, name: str) -> None:
    source = tmp_path / "foo.mbox"
    put(source / name, stream())
    assert classify_apple_mail_mbox(source).kind == "plain_directory"


def test_classification_needs_a_directory(tmp_path: Path) -> None:
    for path in (tmp_path / "missing.mbox", put(tmp_path / "flat.mbox", stream())):
        with pytest.raises(ValueError, match="existing directory"):
            classify_apple_mail_mbox(path)


# Conversion ---------------------------------------------------------------


@pytest.fixture(scope="module")
def expected(tmp_path_factory: pytest.TempPathFactory) -> dict[bool, dict[str, bytes | None]]:
    """The in-process output tree by ``bundles``, which every path must match."""
    trees = {}
    for bundles in (False, True):
        root = tmp_path_factory.mktemp("expected")
        assert all(result.success for result in run(package(root), bundles=bundles))
        trees[bundles] = tree(root / "Foo.markdown")
    return trees


@pytest.mark.parametrize("bundles", [False, True], ids=["flat", "bundles"])
@pytest.mark.parametrize("path", PATHS)
def test_every_path_attributes_records_to_the_package(
    tmp_path: Path, expected: dict[bool, dict[str, bytes | None]], path: str, bundles: bool,
) -> None:
    source = package(tmp_path)
    before = tree(source)
    results = run(source, bundles=bundles, **PATHS[path])
    output = tmp_path.resolve() / "Foo.markdown"
    assert [result.error for result in results] == [None] * 3
    assert [result.source for result in results] == [f"Foo.mbox#message-{index:08d}" for index in (1, 2, 3)]
    for index, result in enumerate(results, 1):
        assert result.mbox is not None and result.output is not None
        assert result.output.is_relative_to(output)
        assert (result.mbox["archive"], result.mbox["package"], result.mbox["index"]) == ("Foo.mbox", "apple_mail", index)
        written = front_matter(result.output)
        assert written["source_mbox"] == result.mbox
        assert written["source"] == ("source.eml" if bundles else result.source)
        assert written["subject"] == f"Synthetic {index}"
    produced = {
        name: data for name, data in tree(output).items() if not name.startswith(".dead-letter-resume")
    }
    assert produced == expected[bundles]
    assert tree(source) == before and not (source / "mbox.markdown").exists()


@pytest.mark.parametrize("path", PATHS)
def test_rejected_records_keep_package_provenance(tmp_path: Path, path: str) -> None:
    source = package(tmp_path, data=POSTMARK + message(1) + POSTMARK + POSTMARK + message(3))
    results = run(source, **PATHS[path])
    assert [result.success for result in results] == [True, False, True]
    rejected = results[1]
    assert rejected.error is not None and rejected.error["code"] == "mbox_empty_message"
    assert rejected.mbox is not None
    assert (rejected.mbox["archive"], rejected.mbox["package"]) == ("Foo.mbox", "apple_mail")


@pytest.mark.parametrize("path", ["in-process", "resume"])
def test_framing_errors_name_the_package_only(tmp_path: Path, path: str) -> None:
    source = package(tmp_path, data=b"not a postmark\n")
    [result] = run(source, **PATHS[path])
    assert (result.source, result.mbox) == ("Foo.mbox", None)
    assert result.error is not None and result.error["code"] == "mbox_archive_error"
    assert str(tmp_path.resolve()) not in result.error["message"]


def test_flat_import_has_no_package_field(tmp_path: Path) -> None:
    [result] = run(put(tmp_path / "flat.mbox", stream(1)))
    assert result.mbox is not None and result.mbox["archive"] == "flat.mbox" and "package" not in result.mbox


@pytest.mark.parametrize("bundles", [False, True], ids=["flat", "bundles"])
@pytest.mark.parametrize("path", RESUMED)
def test_resume_reuses_records(tmp_path: Path, path: str, bundles: bool) -> None:
    source = package(tmp_path)
    first = run(source, bundles=bundles, **PATHS[path])
    again = run(source, bundles=bundles, **PATHS[path])
    assert [(result.recovery or {})["status"] for result in first] == ["new"] * 3
    assert [(result.recovery or {})["status"] for result in again] == ["reused"] * 3
    assert [(result.output, result.mbox) for result in again] == [(result.output, result.mbox) for result in first]


def _only_error(results: list[MboxConversion]) -> str:
    [result] = results
    assert result.mbox is None and result.error is not None
    return result.error["code"]


@pytest.mark.parametrize("path", RESUMED)
def test_resume_binds_the_inner_bytes(tmp_path: Path, path: str) -> None:
    source = package(tmp_path)
    run(source, **PATHS[path])
    (source / "mbox").write_bytes(stream(body="Else"))
    assert _only_error(run(source, **PATHS[path])) == "mbox_resume_mismatch"


def test_resume_binds_the_package_name_and_kind(tmp_path: Path) -> None:
    source = package(tmp_path)
    output = tmp_path.resolve() / "out"
    run(source, output=output, resume=True)
    # The same inner file imported directly is a different contract...
    direct = list(mbox_resume.convert_mbox_resumable(
        source / "mbox", output, ConvertOptions(), MboxLimits(),
        unescape="preserve", timeout_seconds=None, budgets=None,
    ))
    assert _only_error(direct) == "mbox_resume_mismatch"
    # ...and so is a renamed package.
    renamed = source.rename(source.parent / "Bar.mbox")
    assert _only_error(run(renamed, output=output, resume=True)) == "mbox_resume_mismatch"


# Guardrails ---------------------------------------------------------------


@pytest.mark.parametrize("path", ["in-process", "parallel", "resume"])
@pytest.mark.parametrize("inside", ["", "out", "a/b"])
def test_output_inside_the_package_is_refused(tmp_path: Path, path: str, inside: str) -> None:
    source = package(tmp_path)
    before = tree(tmp_path)
    with pytest.raises(AppleMailMboxError, match="outside") as caught:
        run(source, output=source / inside, **PATHS[path])
    assert caught.value.code == "apple_mail_output_inside_source"
    assert tree(tmp_path) == before


@needs_symlinks
def test_linked_output_into_the_package_is_refused(tmp_path: Path) -> None:
    source = package(tmp_path)
    (tmp_path / "link").symlink_to(source, target_is_directory=True)
    (tmp_path / "Foo.markdown").symlink_to(source, target_is_directory=True)
    before = tree(source)
    for output in (tmp_path / "link", tmp_path / "link" / "out", None):
        with pytest.raises(AppleMailMboxError) as caught:
            run(source, output=output)
        assert caught.value.code == "apple_mail_output_inside_source"
    assert tree(source) == before


def test_output_spelled_in_another_case_is_refused(tmp_path: Path) -> None:
    source = package(tmp_path)
    alias = source.parent / "FOO.MBOX"
    if not alias.exists():
        pytest.skip("needs a case-insensitive volume")
    with pytest.raises(AppleMailMboxError):
        run(source, output=alias / "out")
    assert not (source / "out").exists()


def test_output_beside_the_package_is_allowed(tmp_path: Path) -> None:
    source = package(tmp_path)
    for name in ("out", "Foo.mbox-notes", "Foo.markdown"):
        assert ensure_output_outside_package(source, tmp_path / name) == tmp_path.resolve() / name


def test_unsupported_kinds_and_options_are_refused(tmp_path: Path) -> None:
    source = package(tmp_path)
    with pytest.raises(ValueError, match="always preserved"):
        run(source, options=ConvertOptions(delete_eml=True))
    put(source / "1.emlx", emlx())
    with pytest.raises(AppleMailMboxError) as caught:
        run(source)
    assert caught.value.code == "apple_mail_ambiguous"
    (source / "mbox").unlink()
    with pytest.raises(ValueError, match="convert_dir"):
        run(source)
    (source / "1.emlx").unlink()
    with pytest.raises(ValueError, match="export package"):
        run(source)
    assert not (tmp_path / "Foo.markdown").exists()


def _swap_after_classification(monkeypatch: pytest.MonkeyPatch, swap: Any) -> None:
    real = classify_apple_mail_mbox

    def classify(directory: str | Path) -> AppleMailMboxClassification:
        found = real(directory)
        swap(found.inner_mbox)
        return found

    monkeypatch.setattr(apple_mail, "classify_apple_mail_mbox", classify)


@pytest.mark.parametrize("kind", ["file", pytest.param("link", marks=needs_symlinks)])
@pytest.mark.parametrize("path", PATHS)
def test_inner_mbox_swapped_after_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, kind: str,
) -> None:
    source = package(tmp_path)
    secret = put(tmp_path / "secret", stream(body="Secret"))

    def swap(inner: Path) -> None:
        inner.unlink()
        if kind == "link":
            inner.symlink_to(secret)
        else:
            secret.rename(inner)

    _swap_after_classification(monkeypatch, swap)
    results = run(source, **PATHS[path])
    assert _only_error(results) == ("mbox_resume_conflict" if path in RESUMED else "mbox_archive_error")
    assert results[0].error is not None and "secret" not in results[0].error["message"]
    assert not list(tmp_path.rglob("*.md"))


@needs_fifo
@pytest.mark.parametrize("path", ["in-process", "timed", "parallel"])
def test_fifo_swapped_after_classification_does_not_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str,
) -> None:
    def swap(inner: Path) -> None:
        inner.unlink()
        os.mkfifo(inner)

    _swap_after_classification(monkeypatch, swap)
    assert _only_error(run(package(tmp_path), **PATHS[path])) == "mbox_archive_error"


@needs_symlinks
def test_bound_framing_never_follows_a_link(tmp_path: Path) -> None:
    real = put(tmp_path.resolve() / "real", stream(1))
    info = real.stat()
    signature = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    link = tmp_path.resolve() / "link"
    link.symlink_to(real)
    with closing(_frame_mbox(real, expected_signature=signature)) as frames:
        assert len(list(frames)) == 1
    # The link leads to the very file admitted, but is still refused.
    with closing(_frame_mbox(link, expected_signature=signature)) as frames, pytest.raises(MboxFormatError):
        next(frames)


def test_plain_imports_do_not_load_the_classifier(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(apple_mail, "classify_apple_mail_mbox", lambda _path: pytest.fail("classified a flat file"))
    monkeypatch.setattr(importer, "_bound_records", lambda *_a, **_k: pytest.fail("bound a flat file"))
    assert run(put(tmp_path / "flat.mbox", stream(1)))[0].success


def test_mcp_still_rejects_an_export_package(tmp_path: Path) -> None:
    source = package(tmp_path)
    with pytest.raises(ToolError, match="not a regular file"):
        mcp_server.convert_mbox(path=str(source), output_directory=str(tmp_path / "out"))
    assert not (tmp_path / "out").exists()
