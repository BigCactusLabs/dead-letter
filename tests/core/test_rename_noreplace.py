"""The atomic no-replace rename shared by upload publication and MBOX resume."""

from __future__ import annotations

import ctypes
import errno
import os
import sys
from pathlib import Path

import pytest

from dead_letter.core import _rename as rename_module
from dead_letter.core import mbox_resume as resume
from dead_letter.core._rename import NoReplaceRenameUnavailable, rename_noreplace

exclusive_call = pytest.mark.skipif(
    sys.platform not in ("linux", "darwin"), reason="renameat2 and renamex_np exist only on Linux and macOS",
)
posix_only = pytest.mark.skipif(os.name == "nt", reason="Windows uses os.rename, which never replaces")


def _files(tmp_path: Path, existing: bytes | None = None) -> tuple[Path, Path]:
    source, target = tmp_path / ".upload.part", tmp_path / "hello.eml"
    source.write_bytes(b"complete")
    if existing is not None:
        target.write_bytes(existing)
    return source, target


def _raising(error: BaseException):
    def rename(_source: Path, _target: Path) -> None:
        raise error

    return rename


@pytest.mark.usefixtures("requires_exclusive_rename")
def test_moves_to_a_free_name(tmp_path: Path) -> None:
    source, target = _files(tmp_path)

    rename_noreplace(source, target)

    assert not source.exists()
    assert target.read_bytes() == b"complete"


@pytest.mark.parametrize("existing", [b"existing", b""])
@pytest.mark.usefixtures("requires_exclusive_rename")
def test_never_replaces_an_existing_file(tmp_path: Path, existing: bytes) -> None:
    source, target = _files(tmp_path, existing)

    with pytest.raises(FileExistsError) as caught:
        rename_noreplace(source, target)

    assert caught.value.errno == errno.EEXIST
    assert source.read_bytes() == b"complete"
    assert target.read_bytes() == existing


@exclusive_call
@pytest.mark.usefixtures("requires_exclusive_rename")
def test_uses_the_exclusive_call_on_the_real_filesystem(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # renamex_np(RENAME_EXCL) on macOS, renameat2(RENAME_NOREPLACE) on Linux;
    # never a replacing rename, which could overwrite the destination.
    def replacing_rename(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("must not fall back to a replacing rename")

    monkeypatch.setattr(os, "rename", replacing_rename)
    monkeypatch.setattr(os, "replace", replacing_rename)
    source, target = _files(tmp_path, b"existing")

    with pytest.raises(FileExistsError):
        rename_noreplace(source, target)
    rename_noreplace(source, tmp_path / "hello-2.eml")

    assert target.read_bytes() == b"existing"
    assert (tmp_path / "hello-2.eml").read_bytes() == b"complete"
    assert not source.exists()


@posix_only
def test_platform_without_the_call_is_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source, target = _files(tmp_path)
    monkeypatch.setattr(sys, "platform", "sunos5")

    with pytest.raises(NoReplaceRenameUnavailable) as caught:
        rename_noreplace(source, target)
    monkeypatch.undo()

    assert isinstance(caught.value, OSError)
    assert source.read_bytes() == b"complete"
    assert not target.exists()


@exclusive_call
def test_missing_symbol_is_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class LibcWithoutRename:
        pass

    source, target = _files(tmp_path)
    monkeypatch.setattr(ctypes, "CDLL", lambda *_args, **_kwargs: LibcWithoutRename())

    with pytest.raises(NoReplaceRenameUnavailable):
        rename_noreplace(source, target)
    monkeypatch.undo()

    assert source.read_bytes() == b"complete"
    assert not target.exists()


def test_mbox_resume_reports_an_unavailable_rename_as_unsupported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    unavailable = NoReplaceRenameUnavailable("Atomic no-replace rename is unavailable")
    monkeypatch.setattr(resume, "rename_noreplace", _raising(unavailable))

    with pytest.raises(resume.MboxResumeError) as caught:
        resume._rename_directory_noreplace(tmp_path / "pending", tmp_path / "bundle")

    assert (caught.value.code, caught.value.message) == (
        "mbox_resume_unsupported", "Exclusive bundle publication is unavailable",
    )
    assert caught.value.__cause__ is unavailable


@pytest.mark.parametrize("error", [
    FileExistsError(errno.EEXIST, "File exists"),
    OSError(errno.ENOTSUP, "Operation not supported"),
    OSError(errno.EIO, "Input/output error"),
])
def test_mbox_resume_passes_rename_errors_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: OSError,
) -> None:
    monkeypatch.setattr(resume, "rename_noreplace", _raising(error))

    with pytest.raises(OSError) as caught:
        resume._rename_directory_noreplace(tmp_path / "pending", tmp_path / "bundle")

    assert caught.value is error


# The requires_exclusive_rename gate -------------------------------------------

_OPT_OUT = "DEAD_LETTER_TESTS_ALLOW_NO_EXCLUSIVE_RENAME"


@pytest.mark.parametrize("error", [
    OSError(errno.EINVAL, "Invalid argument"),
    NoReplaceRenameUnavailable("Atomic no-replace rename is unavailable"),
], ids=["EINVAL", "unavailable"])
def test_rename_gate_fails_without_the_opt_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: OSError,
) -> None:
    from tests.conftest import check_exclusive_rename

    monkeypatch.delenv(_OPT_OUT, raising=False)
    monkeypatch.setattr(rename_module, "rename_noreplace", _raising(error))

    with pytest.raises(pytest.fail.Exception) as caught:
        try:
            check_exclusive_rename(tmp_path)
        except pytest.skip.Exception as exc:
            # A skip here is the regression this gate exists to prevent.
            raise AssertionError(f"the gate skipped instead of failing: {exc}") from None

    assert _OPT_OUT in str(caught.value)


@pytest.mark.parametrize("error", [
    OSError(errno.EINVAL, "Invalid argument"),
    NoReplaceRenameUnavailable("Atomic no-replace rename is unavailable"),
], ids=["EINVAL", "unavailable"])
def test_rename_gate_skips_with_the_opt_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: OSError,
) -> None:
    from tests.conftest import check_exclusive_rename

    monkeypatch.setenv(_OPT_OUT, "1")
    monkeypatch.setattr(rename_module, "rename_noreplace", _raising(error))

    with pytest.raises(pytest.skip.Exception):
        check_exclusive_rename(tmp_path)


def test_rename_gate_passes_on_the_real_volume(tmp_path: Path) -> None:
    from tests.conftest import check_exclusive_rename

    check_exclusive_rename(tmp_path)
